"""离线灰度观察工具的纯单元检查。"""

from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
OBSERVE_PATH = REPO_ROOT / "ops" / "release" / "observe.py"
SPEC = importlib.util.spec_from_file_location("release_observe", OBSERVE_PATH)
assert SPEC is not None and SPEC.loader is not None
observe = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = observe
SPEC.loader.exec_module(observe)


class PercentileTests(unittest.TestCase):
    def test_p95_uses_same_linear_interpolation_as_telemetry(self) -> None:
        self.assertEqual(observe._percentile([], 0.95), None)
        self.assertEqual(observe._percentile([42.0], 0.95), 42.0)
        self.assertEqual(observe._percentile([float(i) for i in range(1, 21)], 0.95), 19.05)

    def test_window_is_half_open_start_inclusive_end_exclusive(self) -> None:
        start = datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc)
        end = start + timedelta(minutes=20)
        records = [
            observe.NginxRecord("before", start - timedelta(seconds=1), "GET", 200, 1.0),
            observe.NginxRecord("start", start, "GET", 200, 1.0),
            observe.NginxRecord("end", end, "GET", 200, 1.0),
        ]
        issues = observe.IssueCollector()
        selected = observe._unique_in_window(records, start, end, issues)
        self.assertEqual([item.request_id for item in selected], ["start"])
        self.assertFalse(issues.has_issues())

    def test_decision_example_window_can_cover_900_observed_seconds(self) -> None:
        payload = json.loads(
            (REPO_ROOT / "docs" / "release" / "decision.example.json").read_text(
                encoding="utf-8"
            )
        )
        window = payload["window"]
        start = datetime.fromisoformat(window["start"])
        end = datetime.fromisoformat(window["end"])
        self.assertGreaterEqual((end - start).total_seconds(), 900)
        self.assertEqual(window["interval"], "[start, end)")
        self.assertTrue(window["endExclusive"])
        self.assertEqual(window["minimumSeconds"], 900)
        self.assertEqual(window["configuredSeconds"], 1200)

    def test_list_allowlist_excludes_upload_download_and_export(self) -> None:
        self.assertTrue(observe._list_route("/classes"))
        self.assertTrue(observe._list_route("/assignments/{assignment_id}/roster"))
        self.assertFalse(observe._list_route("/assignments/{assignment_id}/submissions"))
        self.assertFalse(observe._list_route("/submissions/{submission_id}/file"))
        self.assertFalse(observe._list_route("/courses/{course_id}/submissions/export"))
        self.assertFalse(observe._list_route("/export-jobs/downloads/{token}"))
        self.assertFalse(observe._list_route("/export-jobs"))


class ReleaseDocumentationTests(unittest.TestCase):
    def test_observe_command_uses_quoted_variables_without_angle_redirects(self) -> None:
        text = (REPO_ROOT / "docs" / "release" / "README.md").read_text(
            encoding="utf-8"
        )
        block = text.split('```bash\nnginx_log=', 1)[1].split('\n```', 1)[0]
        self.assertNotIn("<", block)
        self.assertIn('--nginx-log "$nginx_log"', block)
        self.assertIn('--output "$decision_output"', block)

    def test_docs_distinguish_half_open_window_join_scope_and_session_compatibility(self) -> None:
        release = (REPO_ROOT / "docs" / "release" / "README.md").read_text(
            encoding="utf-8"
        )
        upgrade = (REPO_ROOT / "docs" / "upgrade-guide.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("半开区间 `[start, end)`", release)
        self.assertIn("5xx 同时参与两侧", release)
        self.assertIn("旧 JWT 会被拒绝，用户需要重新登录", release)
        self.assertIn("已有服务端会话可以跨实例继续使用", upgrade)
        self.assertIn("旧令牌格式的一次性兼容切换", upgrade)


if __name__ == "__main__":
    unittest.main()
