"""在临时目录用合成脱敏日志演练灰度放行判定。

这些测试只运行本地离线 CLI，不读取 ``.env*``、不访问网络、数据库、
容器或服务，也不执行任何发布、切流或回滚动作。
"""

from __future__ import annotations

import json
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
OBSERVE = REPO_ROOT / "ops" / "release" / "observe.py"
START = datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc)
END = START + timedelta(minutes=30)
SENSITIVE_SENTINELS = (
    "synthetic-account-should-not-print",
    "Bearer synthetic-token-should-not-print",
    "synthetic-file-name-should-not-print",
    "synthetic-query-should-not-print",
    "synthetic-remote-address-should-not-print",
)


def _manual(status: str = "pass") -> dict:
    return {
        "schemaVersion": 1,
        "candidate": {"reference": "<受控候选记录>"},
        "manualAcceptance": {
            role: {
                "status": status,
                "evidenceRef": f"ticket://synthetic-{role}-acceptance",
                "summary": "只记录合成验收结论，不写账号或附件信息",
            }
            for role in ("admin", "teacher", "student")
        },
    }


class ObserveCliDrill(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="release-observe-drill-")
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _write_logs(self, rows: list[dict]) -> tuple[Path, Path]:
        nginx_path = self.root / "nginx.jsonl"
        app_path = self.root / "app.jsonl"
        nginx_lines: list[str] = []
        app_lines: list[str] = []
        for index, row in enumerate(rows):
            request_id = f"synthetic-{index:04d}"
            at = START + timedelta(seconds=int(row.get("offset", index * 16)))
            status = int(row.get("status", 200))
            duration_ms = float(row.get("durationMs", 100.0))
            event_time = at.isoformat().replace("+00:00", "Z")
            nginx_lines.append(
                json.dumps(
                    {
                        "event": "nginx_api_request",
                        "time": event_time,
                        "requestId": request_id,
                        "method": row["method"],
                        "status": status,
                        "responseBytes": 100,
                        "durationSeconds": duration_ms / 1000.0,
                        "upstreamStatus": str(status),
                        "upstreamSeconds": str(duration_ms / 1000.0),
                        "remote_addr": SENSITIVE_SENTINELS[4],
                        "request_uri": SENSITIVE_SENTINELS[3],
                    },
                    ensure_ascii=False,
                )
            )
            app_lines.append(
                json.dumps(
                    {
                        "event": "http_request",
                        "requestId": request_id,
                        "method": row["method"],
                        "route": row["route"],
                        "status": status,
                        "durationMs": duration_ms,
                        "errorCode": None if status < 400 else f"HTTP_{status}",
                        "account": SENSITIVE_SENTINELS[0],
                        "authorization": SENSITIVE_SENTINELS[1],
                        "fileName": SENSITIVE_SENTINELS[2],
                    },
                    ensure_ascii=False,
                )
            )
        nginx_path.write_text("\n".join(nginx_lines) + "\n", encoding="utf-8")
        app_path.write_text("\n".join(app_lines) + "\n", encoding="utf-8")
        return nginx_path, app_path

    def _manual_file(self, payload: dict) -> Path:
        path = self.root / "manual.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return path

    def _run(
        self,
        nginx: Path,
        app: Path | None,
        manual: Path | None,
        *extra: str,
        output: Path | None = None,
        parse_report: bool = True,
    ) -> tuple[subprocess.CompletedProcess[str], dict]:
        output = output or (self.root / "decision.json")
        command = [
            sys.executable,
            str(OBSERVE),
            "--nginx-log",
            str(nginx),
            "--window-start",
            START.isoformat(),
            "--window-end",
            END.isoformat(),
            "--min-requests",
            "60",
            "--min-window-seconds",
            "900",
            "--min-list-samples",
            "20",
            "--confirm-redacted-input",
            "--output",
            str(output),
            *extra,
        ]
        if app is not None:
            command.extend(("--app-log", str(app)))
        if manual is not None:
            command.extend(("--manual-acceptance", str(manual)))
        result = subprocess.run(
            command,
            cwd=self.root,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=20,
        )
        report = {}
        if parse_report and output.exists():
            report = json.loads(output.read_text(encoding="utf-8"))
        return result, report

    @staticmethod
    def _normal_rows() -> list[dict]:
        rows = [
            {"method": "GET", "route": "/classes", "durationMs": 100.0 + index}
            for index in range(20)
        ]
        rows.extend({"method": "GET", "route": "/me", "durationMs": 80.0} for _ in range(45))
        rows.extend(
            {
                "method": "POST",
                "route": "/assignments/{assignment_id}/submissions",
                "durationMs": 9000.0,
            }
            for _ in range(5)
        )
        rows.extend(
            {
                "method": "GET",
                "route": "/export-jobs/downloads/{token}",
                "durationMs": 10000.0,
            }
            for _ in range(3)
        )
        for index, row in enumerate(rows):
            row["offset"] = index * 15
        return rows

    def test_isolated_normal_run_passes_without_publishing(self) -> None:
        nginx, app = self._write_logs(self._normal_rows())
        manual = self._manual_file(_manual("pass"))
        result, report = self._run(nginx, app, manual)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report["decision"], "PASS")
        self.assertEqual(report["recommendedAction"], "proceed_to_manual_approval")
        self.assertEqual(report["deploymentAction"], "none")
        self.assertEqual(report["metrics"]["requests"], 73)
        self.assertEqual(report["metrics"]["list"]["samples"], 20)
        self.assertLess(report["metrics"]["list"]["p95Ms"], 300)
        self.assertGreaterEqual(report["metrics"]["allRequestsP95Ms"], 9000)
        self.assertEqual(report["manualAcceptance"]["status"], "pass")

        combined = result.stdout + json.dumps(report, ensure_ascii=False)
        for sentinel in SENSITIVE_SENTINELS:
            self.assertNotIn(sentinel, combined)
        self.assertNotIn(str(self.root), combined)
        self.assertEqual(report["window"]["interval"], "[start, end)")
        self.assertTrue(report["window"]["endExclusive"])
        self.assertGreaterEqual(report["window"]["observedSeconds"], 900)
        output = self.root / "decision.json"
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
        self.assertEqual(list(self.root.glob(".decision.json.observe-*")), [])

    def test_five_xx_hard_stop_recommends_rollback_without_executing_it(self) -> None:
        rows = [
            {"method": "GET", "route": "/classes", "durationMs": 110.0}
            for _ in range(54)
        ]
        rows.extend(
            {"method": "GET", "route": "/classes", "status": 500, "durationMs": 120.0}
            for _ in range(6)
        )
        for index, row in enumerate(rows):
            row["offset"] = index * 16
        nginx, app = self._write_logs(rows)
        manual = self._manual_file(_manual("pass"))
        result, report = self._run(nginx, app, manual)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(report["decision"], "STOP")
        self.assertEqual(report["recommendedAction"], "rollback_or_recover")
        self.assertEqual(report["deploymentAction"], "none")
        self.assertEqual(report["metrics"]["errors5xx"], 6)
        self.assertAlmostEqual(report["metrics"]["errorRate"], 0.1)
        error_gate = next(item for item in report["gates"] if item["name"] == "errorRate")
        self.assertEqual(error_gate["status"], "stop")

    def test_explicit_manual_stop_is_hard_stop(self) -> None:
        nginx, app = self._write_logs(self._normal_rows())
        manual = self._manual_file(_manual("stop"))
        result, report = self._run(nginx, app, manual)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(report["decision"], "STOP")
        self.assertEqual(report["manualAcceptance"]["status"], "stop")
        self.assertEqual(report["deploymentAction"], "none")

    def test_insufficient_request_and_window_sample_stays_pending(self) -> None:
        rows = [
            {"method": "GET", "route": "/classes", "durationMs": 100.0, "offset": index * 20}
            for index in range(5)
        ]
        nginx, app = self._write_logs(rows)
        manual = self._manual_file(_manual("pass"))
        result, report = self._run(nginx, app, manual)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(report["decision"], "HOLD")
        self.assertEqual(report["recommendedAction"], "hold_and_collect_evidence")
        gates = {item["name"]: item["status"] for item in report["gates"]}
        self.assertEqual(gates["requestSample"], "hold")
        self.assertEqual(gates["sampleWindow"], "hold")
        self.assertEqual(gates["listSamples"], "hold")

    def test_missing_manual_acceptance_cannot_pass(self) -> None:
        nginx, app = self._write_logs(self._normal_rows())
        result, report = self._run(nginx, app, None)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(report["decision"], "HOLD")
        self.assertEqual(report["manualAcceptance"]["status"], "pending")
        self.assertIn(
            {"source": "manual", "code": "missing_manual_acceptance", "count": 1},
            report["issues"],
        )

    def test_missing_app_telemetry_cannot_pass(self) -> None:
        nginx, _app = self._write_logs(self._normal_rows())
        manual = self._manual_file(_manual("pass"))
        result, report = self._run(nginx, None, manual)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(report["decision"], "HOLD")
        self.assertEqual(report["metrics"]["list"]["samples"], 0)
        self.assertIn(
            {"source": "app", "code": "missing_log", "count": 1},
            report["issues"],
        )

    def test_invalid_json_line_holds_and_does_not_echo_content(self) -> None:
        nginx, app = self._write_logs(self._normal_rows())
        with nginx.open("a", encoding="utf-8") as handle:
            handle.write("not-json synthetic-sensitive-line\n")
        manual = self._manual_file(_manual("pass"))
        result, report = self._run(nginx, app, manual)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(report["decision"], "HOLD")
        self.assertNotIn("synthetic-sensitive-line", result.stdout)
        self.assertIn(
            {"source": "nginx", "code": "invalid_json_line", "count": 1},
            report["issues"],
        )

    def test_slow_list_is_performance_hold_not_automatic_rollback(self) -> None:
        rows = [
            {"method": "GET", "route": "/classes", "durationMs": 1000.0}
            for _ in range(20)
        ]
        rows.extend({"method": "GET", "route": "/me", "durationMs": 90.0} for _ in range(40))
        for index, row in enumerate(rows):
            row["offset"] = index * 16
        nginx, app = self._write_logs(rows)
        manual = self._manual_file(_manual("pass"))
        result, report = self._run(nginx, app, manual)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(report["decision"], "HOLD")
        self.assertEqual(report["recommendedAction"], "hold_and_collect_evidence")
        gate = next(item for item in report["gates"] if item["name"] == "listP95")
        self.assertEqual(gate["status"], "hold")
        self.assertGreaterEqual(report["metrics"]["list"]["p95Ms"], 1000)

    def test_join_ratio_counts_5xx_in_both_numerator_and_denominator(self) -> None:
        rows = [
            {"method": "GET", "route": "/classes", "durationMs": 100.0}
            for _ in range(10)
        ]
        rows.extend(
            {"method": "GET", "route": "/classes", "status": 500, "durationMs": 120.0}
            for _ in range(10)
        )
        for index, row in enumerate(rows):
            row["offset"] = index * 50
        nginx, app = self._write_logs(rows)
        manual = self._manual_file(_manual("pass"))
        result, report = self._run(
            nginx,
            app,
            manual,
            "--min-requests",
            "10",
            "--min-list-samples",
            "1",
            "--max-error-rate",
            "1",
            output=self.root / "join-boundary.json",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report["decision"], "PASS")
        self.assertEqual(report["sources"]["app"]["joinedRequests"], 20)
        self.assertEqual(report["sources"]["app"]["joinRatio"], 1.0)
        self.assertLessEqual(report["sources"]["app"]["joinRatio"], 1.0)
        self.assertFalse(
            any(issue["code"] == "telemetry_join_below_0_8" for issue in report["issues"])
        )

    def test_join_ratio_cannot_be_rescued_by_well_logged_5xx(self) -> None:
        rows = [
            {"method": "GET", "route": "/classes", "durationMs": 100.0}
            for _ in range(10)
        ]
        rows.extend(
            {"method": "GET", "route": "/classes", "status": 500, "durationMs": 120.0}
            for _ in range(10)
        )
        for index, row in enumerate(rows):
            row["offset"] = index * 50
        nginx, app = self._write_logs(rows)
        app_lines = app.read_text(encoding="utf-8").splitlines()
        # 仅保留 4/10 个非 5xx 应用事件，同时保留全部 10 个 5xx 应用事件。
        kept = app_lines[:4] + app_lines[10:]
        app.write_text("\n".join(kept) + "\n", encoding="utf-8")
        manual = self._manual_file(_manual("pass"))
        result, report = self._run(
            nginx,
            app,
            manual,
            "--min-requests",
            "10",
            "--min-list-samples",
            "1",
            "--max-error-rate",
            "1",
            output=self.root / "join-coverage.json",
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(report["decision"], "HOLD")
        self.assertEqual(report["sources"]["app"]["joinedRequests"], 14)
        self.assertEqual(report["sources"]["app"]["joinRatio"], 0.7)
        self.assertIn(
            {"source": "app", "code": "telemetry_join_below_0_8", "count": 1},
            report["issues"],
        )

    def test_manual_status_array_is_safe_redacted_hold(self) -> None:
        nginx, app = self._write_logs(self._normal_rows())
        payload = _manual("pass")
        invalid_status = "synthetic-sensitive-status-should-not-print"
        payload["manualAcceptance"]["admin"]["status"] = [invalid_status]
        manual = self._manual_file(payload)
        result, report = self._run(nginx, app, manual)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(report["decision"], "HOLD")
        self.assertEqual(report["manualAcceptance"]["roles"]["admin"], "pending")
        self.assertIn(
            {"source": "manual", "code": "admin_acceptance_incomplete", "count": 1},
            report["issues"],
        )
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn(invalid_status, result.stdout + result.stderr)

    def test_output_refuses_to_overwrite_input(self) -> None:
        nginx, app = self._write_logs(self._normal_rows())
        manual = self._manual_file(_manual("pass"))
        original = nginx.read_bytes()
        result, _report = self._run(
            nginx,
            app,
            manual,
            output=nginx,
            parse_report=False,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('"error": "output_exists_no_overwrite"', result.stdout)
        self.assertEqual(nginx.read_bytes(), original)
        self.assertEqual(list(self.root.glob(".nginx.jsonl.observe-*")), [])

    def test_output_refuses_existing_evidence(self) -> None:
        nginx, app = self._write_logs(self._normal_rows())
        manual = self._manual_file(_manual("pass"))
        output = self.root / "existing-evidence.json"
        original = b"existing-redacted-evidence\n"
        output.write_bytes(original)
        result, _report = self._run(
            nginx,
            app,
            manual,
            output=output,
            parse_report=False,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('"error": "output_exists_no_overwrite"', result.stdout)
        self.assertEqual(output.read_bytes(), original)
        self.assertEqual(list(self.root.glob(".existing-evidence.json.observe-*")), [])

    def test_output_refuses_symlink_and_preserves_target(self) -> None:
        nginx, app = self._write_logs(self._normal_rows())
        manual = self._manual_file(_manual("pass"))
        target = self.root / "existing-evidence.json"
        target.write_text("original-evidence-must-remain\n", encoding="utf-8")
        output = self.root / "decision-link.json"
        output.symlink_to(target)
        result, _report = self._run(
            nginx,
            app,
            manual,
            output=output,
            parse_report=False,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('"error": "output_exists_no_overwrite"', result.stdout)
        self.assertTrue(output.is_symlink())
        self.assertEqual(
            target.read_text(encoding="utf-8"),
            "original-evidence-must-remain\n",
        )
        self.assertEqual(list(self.root.glob(".decision-link.json.observe-*")), [])

    def test_end_timestamp_is_excluded_from_half_open_window(self) -> None:
        rows = self._normal_rows()
        rows[0]["offset"] = 0
        rows[1]["offset"] = int((END - START).total_seconds())
        nginx, app = self._write_logs(rows)
        manual = self._manual_file(_manual("pass"))
        result, report = self._run(nginx, app, manual)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(report["metrics"]["requests"], len(rows) - 1)
        self.assertTrue(report["window"]["endExclusive"])
        self.assertEqual(report["window"]["interval"], "[start, end)")


if __name__ == "__main__":
    unittest.main()
