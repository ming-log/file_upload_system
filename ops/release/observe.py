#!/usr/bin/env python3
"""离线灰度观察判定工具。

只读取命令行显式给出的 Nginx 脱敏 JSONL、应用 telemetry JSONL 和可选的
人工验收记录，输出去标识化的聚合结果。工具不访问网络、数据库、环境文件
或服务，不执行发布、切流、回滚，也不会修改输入文件。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import stat
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

SCHEMA_VERSION = 1
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
METHOD_RE = re.compile(r"^[A-Z]{3,10}$")
VALID_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}

# 只把明确的列表/聚合读取路由纳入列表 p95。上传、下载、导出和单对象
# 读取即使同为 GET 也不在集合内，避免把长耗时文件操作误称为“列表 p95”。
LIST_ROUTES = frozenset(
    {
        "/classes",
        "/classes/summary",
        "/classes/{class_id}/students",
        "/students",
        "/courses",
        "/assignments",
        "/assignments/summary",
        "/assignments/{assignment_id}/roster",
        "/submissions",
        "/users",
        "/me/sessions",
        "/me/assignments",
    }
)
MANUAL_ROLES = ("admin", "teacher", "student")


@dataclass(frozen=True)
class NginxRecord:
    request_id: str
    at: datetime
    method: str
    status: int
    duration_ms: float


@dataclass(frozen=True)
class AppRecord:
    request_id: str
    method: str
    route: str
    status: int
    duration_ms: float


class IssueCollector:
    """按来源和固定错误码汇总输入问题，不保留原始日志内容。"""

    def __init__(self) -> None:
        self._counts: Counter[tuple[str, str]] = Counter()

    def add(self, source: str, code: str, count: int = 1) -> None:
        self._counts[(source, code)] += count

    def as_list(self) -> list[dict[str, Any]]:
        return [
            {"source": source, "code": code, "count": count}
            for (source, code), count in sorted(self._counts.items())
        ]

    def has_issues(self) -> bool:
        return bool(self._counts)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _round(value: Optional[float], digits: int = 3) -> Optional[float]:
    return None if value is None else round(value, digits)


def _percentile(values: Iterable[float], fraction: float) -> Optional[float]:
    ordered = sorted(values)
    if not ordered:
        return None
    if len(ordered) == 1:
        return ordered[0]
    position = max(0.0, min(1.0, fraction)) * (len(ordered) - 1)
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def _parse_time(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    candidate = value.strip()
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(float(value)) or value < 0:
        return None
    return float(value)


def _integer(value: Any, *, minimum: int = 0, maximum: int = 599) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < minimum or value > maximum:
        return None
    return value


def _read_json_records(
    path: str, source: str, issues: IssueCollector
) -> tuple[list[Any], Optional[str]]:
    try:
        raw = Path(path).read_bytes()
    except OSError:
        issues.add(source, "log_unreadable")
        return [], None
    digest = hashlib.sha256(raw).hexdigest()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        issues.add(source, "invalid_utf8")
        return [], digest

    stripped = text.lstrip()
    if stripped.startswith("["):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            issues.add(source, "invalid_json")
            return [], digest
        if not isinstance(payload, list):
            issues.add(source, "invalid_json_container")
            return [], digest
        records: list[Any] = []
        for item in payload:
            if isinstance(item, dict):
                records.append(item)
            else:
                issues.add(source, "invalid_record")
        return records, digest

    # 人工验收模板通常是一个格式化的 JSON 对象；JSONL 则整体解析会失败，
    # 此时再逐行读取。两种路径都不回显原始内容。
    if stripped.startswith("{"):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            return [payload], digest
        if payload is not None:
            issues.add(source, "invalid_json_container")
            return [], digest

    records = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            issues.add(source, "invalid_json_line")
            continue
        if isinstance(item, dict):
            records.append(item)
        else:
            issues.add(source, "invalid_record")
    return records, digest


def _parse_nginx(records: Iterable[Any], issues: IssueCollector) -> list[NginxRecord]:
    parsed: list[NginxRecord] = []
    for item in records:
        if item.get("event") != "nginx_api_request":
            issues.add("nginx", "unexpected_event")
            continue
        request_id = item.get("requestId")
        at = _parse_time(item.get("time"))
        method = item.get("method")
        status = _integer(item.get("status"), minimum=100, maximum=599)
        duration_s = _number(item.get("durationSeconds"))
        if (
            not isinstance(request_id, str)
            or REQUEST_ID_RE.fullmatch(request_id) is None
            or at is None
            or not isinstance(method, str)
            or METHOD_RE.fullmatch(method) is None
            or method not in VALID_METHODS
            or status is None
            or duration_s is None
        ):
            issues.add("nginx", "invalid_record")
            continue
        parsed.append(
            NginxRecord(
                request_id=request_id,
                at=at,
                method=method,
                status=status,
                duration_ms=duration_s * 1000.0,
            )
        )
    return parsed


def _parse_app(records: Iterable[Any], issues: IssueCollector) -> list[AppRecord]:
    parsed: list[AppRecord] = []
    for item in records:
        if item.get("event") != "http_request":
            issues.add("app", "unexpected_event")
            continue
        request_id = item.get("requestId")
        method = item.get("method")
        route = item.get("route")
        status = _integer(item.get("status"), minimum=100, maximum=599)
        duration_ms = _number(item.get("durationMs"))
        if (
            not isinstance(request_id, str)
            or REQUEST_ID_RE.fullmatch(request_id) is None
            or not isinstance(method, str)
            or METHOD_RE.fullmatch(method) is None
            or method not in VALID_METHODS
            or not isinstance(route, str)
            or len(route) > 256
            or ("?" in route)
            or (not route.startswith("/") and route != "<unmatched>")
            or status is None
            or duration_ms is None
        ):
            issues.add("app", "invalid_record")
            continue
        parsed.append(
            AppRecord(
                request_id=request_id,
                method=method,
                route=route,
                status=status,
                duration_ms=duration_ms,
            )
        )
    return parsed


def _unique_in_window(
    records: list[NginxRecord],
    window_start: datetime,
    window_end: datetime,
    issues: IssueCollector,
) -> list[NginxRecord]:
    selected = [record for record in records if window_start <= record.at < window_end]
    seen: set[str] = set()
    unique: list[NginxRecord] = []
    for record in selected:
        if record.request_id in seen:
            issues.add("nginx", "duplicate_request_id")
            continue
        seen.add(record.request_id)
        unique.append(record)
    return unique


def _load_manual(path: Optional[str], issues: IssueCollector) -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": "pending",
        "roles": {role: "pending" for role in MANUAL_ROLES},
    }
    if path is None:
        issues.add("manual", "missing_manual_acceptance")
        return result

    records, digest = _read_json_records(path, "manual", issues)
    if digest is None:
        return result
    if len(records) != 1:
        issues.add("manual", "invalid_record_count")
        return result
    payload = records[0]
    acceptance = payload.get("manualAcceptance")
    if not isinstance(acceptance, dict):
        issues.add("manual", "missing_manual_acceptance")
        return result

    role_states: dict[str, str] = {}
    has_stop = False
    for role in MANUAL_ROLES:
        entry = acceptance.get(role)
        if not isinstance(entry, dict):
            role_states[role] = "pending"
            issues.add("manual", f"missing_{role}_acceptance")
            continue
        raw_state = entry.get("status")
        evidence_ref = entry.get("evidenceRef")
        if isinstance(raw_state, str) and raw_state in {"stop", "failed", "fail"}:
            role_states[role] = "stop"
            has_stop = True
        elif (
            raw_state == "pass"
            and isinstance(evidence_ref, str)
            and evidence_ref.strip()
            and not evidence_ref.strip().startswith("<")
        ):
            role_states[role] = "pass"
        else:
            role_states[role] = "pending"
            issues.add("manual", f"{role}_acceptance_incomplete")
    result["roles"] = role_states
    if has_stop:
        result["status"] = "stop"
    elif all(value == "pass" for value in role_states.values()):
        result["status"] = "pass"
    else:
        result["status"] = "pending"
    return result


def _list_route(route: str) -> bool:
    normalized = route.rstrip("/") or "/"
    return normalized in LIST_ROUTES


def _gate(name: str, status: str, detail: str) -> dict[str, str]:
    return {"name": name, "status": status, "detail": detail}


def evaluate(
    *,
    nginx_path: Optional[str],
    app_path: Optional[str],
    manual_path: Optional[str],
    window_start: datetime,
    window_end: datetime,
    min_requests: int,
    min_window_seconds: float,
    min_list_samples: int,
    max_error_rate: float,
    max_auth_reject_rate: float,
    list_p95_ms: float,
) -> dict[str, Any]:
    issues = IssueCollector()
    nginx_raw: list[Any] = []
    app_raw: list[Any] = []
    nginx_digest: Optional[str] = None
    app_digest: Optional[str] = None

    if nginx_path is None:
        issues.add("nginx", "missing_log")
    else:
        nginx_raw, nginx_digest = _read_json_records(nginx_path, "nginx", issues)
    if app_path is None:
        issues.add("app", "missing_log")
    else:
        app_raw, app_digest = _read_json_records(app_path, "app", issues)

    nginx_all = _parse_nginx(nginx_raw, issues)
    app_all = _parse_app(app_raw, issues)
    nginx_records = _unique_in_window(nginx_all, window_start, window_end, issues)

    by_request_id = {record.request_id: record for record in nginx_records}
    app_seen: set[str] = set()
    joined: list[tuple[NginxRecord, AppRecord]] = []
    for app_record in app_all:
        if app_record.request_id not in by_request_id:
            continue
        if app_record.request_id in app_seen:
            issues.add("app", "duplicate_request_id")
            continue
        app_seen.add(app_record.request_id)
        edge_record = by_request_id[app_record.request_id]
        if (
            app_record.method != edge_record.method
            or app_record.status != edge_record.status
        ):
            issues.add("app", "edge_join_mismatch")
            continue
        joined.append((edge_record, app_record))

    requests = len(nginx_records)
    # 关联率分子和分母都使用同一窗口的全部 Nginx 请求；5xx 必须同时参与
    # 两侧，避免分子/分母口径不同导致超过 100% 或掩盖关联缺失。
    join_ratio = len(joined) / requests if requests else None
    if nginx_path is not None and app_path is not None:
        if join_ratio is not None and join_ratio < 0.8:
            issues.add("app", "telemetry_join_below_0_8")

    error_count = sum(1 for record in nginx_records if 500 <= record.status <= 599)
    auth_reject_count = sum(
        1 for record in nginx_records if record.status in {401, 403}
    )
    error_rate = error_count / requests if requests else None
    auth_reject_rate = auth_reject_count / requests if requests else None
    status_counts = Counter(str(record.status) for record in nginx_records)
    all_latencies = [record.duration_ms for record in nginx_records]
    all_p95 = _percentile(all_latencies, 0.95)

    list_latencies: list[float] = []
    for edge_record, app_record in joined:
        if (
            edge_record.method == "GET"
            and app_record.method == "GET"
            and _list_route(app_record.route)
            and 200 <= edge_record.status < 400
        ):
            list_latencies.append(app_record.duration_ms)
    list_p95 = _percentile(list_latencies, 0.95)

    observed_start = min((record.at for record in nginx_records), default=None)
    observed_end = max((record.at for record in nginx_records), default=None)
    observed_span = (
        (observed_end - observed_start).total_seconds()
        if observed_start is not None and observed_end is not None
        else None
    )
    configured_span = (window_end - window_start).total_seconds()

    manual = _load_manual(manual_path, issues)

    gates = [
        _gate(
            "inputIntegrity",
            "pass" if not issues.has_issues() else "hold",
            "显式输入可解析且字段完整"
            if not issues.has_issues()
            else "输入缺失、格式不完整或日志无法可靠关联",
        ),
        _gate(
            "sampleWindow",
            "pass"
            if configured_span >= min_window_seconds
            and observed_span is not None
            and observed_span >= min_window_seconds
            else "hold",
            "配置窗口和实际观测跨度均达到要求"
            if configured_span >= min_window_seconds
            and observed_span is not None
            and observed_span >= min_window_seconds
            else "配置窗口或实际观测跨度不足",
        ),
        _gate(
            "requestSample",
            "pass" if requests >= min_requests else "hold",
            "请求样本达到最小数量"
            if requests >= min_requests
            else "请求样本不足",
        ),
        _gate(
            "errorRate",
            "stop"
            if error_rate is not None and error_rate > max_error_rate
            else ("pass" if error_rate is not None else "hold"),
            "5xx 错误率超过硬停止阈值"
            if error_rate is not None and error_rate > max_error_rate
            else (
                "5xx 错误率在阈值内"
                if error_rate is not None
                else "缺少 Nginx 错误率样本"
            ),
        ),
        _gate(
            "authRejectRate",
            "hold"
            if auth_reject_rate is not None and auth_reject_rate > max_auth_reject_rate
            else ("pass" if auth_reject_rate is not None else "hold"),
            "401/403 比例异常，需人工核查是否为鉴权故障"
            if auth_reject_rate is not None and auth_reject_rate > max_auth_reject_rate
            else (
                "401/403 比例未超过人工复核线"
                if auth_reject_rate is not None
                else "缺少 Nginx 鉴权拒绝样本"
            ),
        ),
        _gate(
            "listSamples",
            "pass" if len(list_latencies) >= min_list_samples else "hold",
            "列表成功样本达到最小数量"
            if len(list_latencies) >= min_list_samples
            else "列表成功样本不足，不能用上传/导出/单对象请求补齐",
        ),
        _gate(
            "listP95",
            "hold"
            if list_p95 is not None and list_p95 > list_p95_ms
            else ("pass" if list_p95 is not None else "hold"),
            "列表 p95 超过性能复核线，属于建议复核而非自动回滚"
            if list_p95 is not None and list_p95 > list_p95_ms
            else (
                "列表 p95 在复核线内"
                if list_p95 is not None
                else "缺少列表 p95 样本"
            ),
        ),
        _gate(
            "manualAcceptance",
            manual["status"],
            "三角色人工验收通过"
            if manual["status"] == "pass"
            else (
                "人工验收明确失败"
                if manual["status"] == "stop"
                else "人工验收缺失或未完成"
            ),
        ),
    ]

    gate_states = {gate["status"] for gate in gates}
    if "stop" in gate_states:
        decision = "STOP"
        recommended_action = "rollback_or_recover"
    elif gate_states & {"hold", "pending"}:
        decision = "HOLD"
        recommended_action = "hold_and_collect_evidence"
    else:
        decision = "PASS"
        recommended_action = "proceed_to_manual_approval"

    return {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": _utc_now(),
        "disclaimer": (
            "仅供人工放行复核；"
            "工具不会发布、切流、回滚或修改任何服务。"
        ),
        "window": {
            "start": window_start.isoformat(),
            "end": window_end.isoformat(),
            "interval": "[start, end)",
            "endExclusive": True,
            "configuredSeconds": round(configured_span, 3),
            "observedStart": observed_start.isoformat() if observed_start else None,
            "observedEnd": observed_end.isoformat() if observed_end else None,
            "observedSeconds": _round(observed_span),
            "minimumSeconds": min_window_seconds,
        },
        "sources": {
            "nginx": {
                "provided": nginx_path is not None,
                "sha256": nginx_digest,
                "recordsInWindow": requests,
            },
            "app": {
                "provided": app_path is not None,
                "sha256": app_digest,
                "joinedRequests": len(joined),
                "joinRatio": _round(join_ratio, 4),
            },
        },
        "metrics": {
            "requests": requests,
            "statusCounts": dict(sorted(status_counts.items(), key=lambda item: int(item[0]))),
            "errors5xx": error_count,
            "errorRate": _round(error_rate, 6),
            "authRejections401403": auth_reject_count,
            "authRejectRate": _round(auth_reject_rate, 6),
            "allRequestsP95Ms": _round(all_p95),
            "allRequestsP95Note": (
                "包含上传、下载和导出，只作运行观察，不是列表 SLA"
            ),
            "list": {
                "samples": len(list_latencies),
                "p95Ms": _round(list_p95),
                "thresholdMs": list_p95_ms,
                "scope": "仅 GET 且命中固定列表路由白名单的 2xx/3xx",
            },
        },
        "thresholds": {
            "minimumRequests": min_requests,
            "minimumWindowSeconds": min_window_seconds,
            "minimumListSamples": min_list_samples,
            "maximumErrorRate": max_error_rate,
            "maximumAuthRejectRate": max_auth_reject_rate,
            "listP95Ms": list_p95_ms,
        },
        "gates": gates,
        "issues": issues.as_list(),
        "manualAcceptance": manual,
        "decision": decision,
        "recommendedAction": recommended_action,
        "deploymentAction": "none",
    }


def _fraction(value: str) -> float:
    raw = value.strip()
    try:
        parsed = float(raw[:-1]) / 100.0 if raw.endswith("%") else float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("必须是 0 到 1 的小数或百分数") from exc
    if not 0.0 <= parsed <= 1.0:
        raise argparse.ArgumentTypeError("比例必须在 0 到 1 之间")
    return parsed


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("必须是正整数") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("必须是正整数")
    return parsed


def _positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("必须是正数") from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("必须是正数")
    return parsed


def _window_arg(value: str) -> datetime:
    parsed = _parse_time(value)
    if parsed is None:
        raise argparse.ArgumentTypeError("必须为带时区的 ISO-8601 时间")
    return parsed


def _write_output_exclusive(path_text: str, content: str) -> Optional[str]:
    """在目标目录原子创建 0600 文件；任何既有路径都不覆盖。"""

    target = Path(path_text)
    parent = target.parent
    try:
        parent_info = parent.lstat()
    except OSError:
        return "output_parent_invalid"
    if stat.S_ISLNK(parent_info.st_mode) or not stat.S_ISDIR(parent_info.st_mode):
        return "output_parent_invalid"

    try:
        target.lstat()
    except FileNotFoundError:
        pass
    except OSError:
        return "output_target_invalid"
    else:
        return "output_exists_no_overwrite"

    descriptor: Optional[int] = None
    temporary: Optional[Path] = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{target.name}.observe-",
            dir=str(parent),
        )
        temporary = Path(temporary_name)
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = None
            handle.write(content.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())

        # 同目录硬链接提供排他原子发布：目标已存在（含符号链接）时失败，
        # 不会截断或跟随后写目标；临时文件只包含本次完整内容。
        os.link(temporary, target)
        # 硬链接成功后最终文件已经完整发布。目录 fsync 仅尽力提高持久性，
        # 其失败不能再把已发布的新文件误报为“未创建”。
        try:
            directory_fd = os.open(
                parent,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
            )
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
        return None
    except FileExistsError:
        return "output_exists_no_overwrite"
    except (OSError, ValueError):
        return "output_write_failed"
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if temporary is not None:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "离线核算脱敏灰度日志并给出放行建议；绝不执行发布或回滚。"
        ),
        allow_abbrev=False,
    )
    parser.add_argument("--nginx-log", help="显式指定的 Nginx api_sanitized JSONL")
    parser.add_argument("--app-log", help="显式指定的 app.telemetry http_request JSONL")
    parser.add_argument("--manual-acceptance", help="可选的脱敏人工验收 JSON")
    parser.add_argument("--window-start", required=True, type=_window_arg)
    parser.add_argument("--window-end", required=True, type=_window_arg)
    parser.add_argument("--min-requests", type=_positive_int, default=200)
    parser.add_argument("--min-window-seconds", type=_positive_float, default=900.0)
    parser.add_argument("--min-list-samples", type=_positive_int, default=100)
    parser.add_argument("--max-error-rate", type=_fraction, default=0.02)
    parser.add_argument("--max-auth-reject-rate", type=_fraction, default=0.05)
    parser.add_argument("--list-p95-ms", type=_positive_float, default=300.0)
    parser.add_argument(
        "--output", help="可选 JSON 判定结果路径；应位于限权私有目录"
    )
    parser.add_argument(
        "--confirm-redacted-input",
        action="store_true",
        help="确认输入均为合成或已脱敏日志，且证据不会进入版本库",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.confirm_redacted_input:
        parser.error(
            "必须先确认输入为合成或已脱敏日志（--confirm-redacted-input）"
        )
    if args.window_end <= args.window_start:
        parser.error("--window-end 必须晚于 --window-start")
    if args.nginx_log is None and args.app_log is None:
        parser.error("至少显式指定 --nginx-log 或 --app-log")

    report = evaluate(
        nginx_path=args.nginx_log,
        app_path=args.app_log,
        manual_path=args.manual_acceptance,
        window_start=args.window_start,
        window_end=args.window_end,
        min_requests=args.min_requests,
        min_window_seconds=args.min_window_seconds,
        min_list_samples=args.min_list_samples,
        max_error_rate=args.max_error_rate,
        max_auth_reject_rate=args.max_auth_reject_rate,
        list_p95_ms=args.list_p95_ms,
    )
    rendered = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
    if args.output:
        error_code = _write_output_exclusive(args.output, rendered + "\n")
        if error_code is not None:
            # 不回显路径、异常文本或任何输入内容。
            print(
                json.dumps(
                    {
                        "schemaVersion": SCHEMA_VERSION,
                        "decision": "HOLD",
                        "error": error_code,
                        "deploymentAction": "none",
                    },
                    ensure_ascii=False,
                )
            )
            return 2
    print(rendered)
    return {"PASS": 0, "HOLD": 2, "STOP": 3}[report["decision"]]


if __name__ == "__main__":
    sys.exit(main())
