"""Low-overhead HTTP and process observability for the FastAPI application.

The module deliberately records only bounded, aggregate operational data.  It never
logs query strings, request bodies, authorization headers, account identifiers,
file names, or exception messages.  A matched route is recorded by its template
(for example ``/assignments/{assignment_id}``), which keeps both personal data and
metric cardinality under control.

Installation is side-effect free apart from registering middleware, exception
handlers, an admin-only snapshot route, and an event-loop lag sampler.  It performs
no database DDL and does not read application data.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
import uuid
from collections import Counter, deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, MutableMapping, Optional

from fastapi import Depends, FastAPI, Request
from fastapi.exception_handlers import (
    http_exception_handler,
    request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

__all__ = [
    "ObservabilityMiddleware",
    "TelemetryState",
    "install_telemetry",
    "valid_request_id",
]

logger = logging.getLogger("app.telemetry")

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_LATENCY_CAPACITY = 4096
_LOOP_LAG_CAPACITY = 2048
_ROUTE_CAPACITY = 256


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float, *, minimum: float = 0.05) -> float:
    try:
        return max(minimum, float(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


def valid_request_id(value: Optional[str]) -> Optional[str]:
    """Return a caller supplied request ID only when it is safe and bounded."""

    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not _REQUEST_ID_RE.fullmatch(candidate):
        return None
    return candidate


def _percentile(values: list[float], percentile: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = max(0.0, min(1.0, percentile)) * (len(ordered) - 1)
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def _rounded(value: Optional[float], digits: int = 3) -> Optional[float]:
    return None if value is None else round(value, digits)


def _read_process_resources() -> dict[str, Any]:
    """Read cheap process and temp-disk counters without traversing user files."""

    result: dict[str, Any] = {
        "processRssBytes": None,
        "processVirtualBytes": None,
        "threadCount": threading.active_count(),
        "openFileDescriptors": None,
        "tempDiskFreeBytes": None,
        "tempDiskTotalBytes": None,
    }
    try:
        page_size = int(os.sysconf("SC_PAGE_SIZE"))
        with open("/proc/self/statm", "r", encoding="ascii") as statm:
            fields = statm.read().split()
        if len(fields) >= 2:
            result["processVirtualBytes"] = int(fields[0]) * page_size
            result["processRssBytes"] = int(fields[1]) * page_size
    except (OSError, ValueError, IndexError):
        pass
    try:
        result["openFileDescriptors"] = len(os.listdir("/proc/self/fd"))
    except OSError:
        pass
    try:
        usage = os.statvfs(tempfile.gettempdir())
        result["tempDiskFreeBytes"] = int(usage.f_bavail) * int(usage.f_frsize)
        result["tempDiskTotalBytes"] = int(usage.f_blocks) * int(usage.f_frsize)
    except OSError:
        pass
    return result


class TelemetryState:
    """Bounded in-process counters and sampled resource observations."""

    def __init__(
        self,
        *,
        loop_interval_seconds: float = 0.5,
        resource_cache_seconds: float = 5.0,
    ) -> None:
        self.started_at = time.time()
        self.started_monotonic = time.monotonic()
        self.loop_interval_seconds = loop_interval_seconds
        self.resource_cache_seconds = resource_cache_seconds
        self.total_requests = 0
        self.in_flight = 0
        self.by_method: Counter[str] = Counter()
        self.by_status: Counter[str] = Counter()
        self.error_codes: Counter[str] = Counter()
        self.route_counts: Counter[str] = Counter()
        self.latencies_ms: deque[float] = deque(maxlen=_LATENCY_CAPACITY)
        self.loop_lag_ms: deque[float] = deque(maxlen=_LOOP_LAG_CAPACITY)
        self.last_resource: dict[str, Any] = {}
        self._resource_observed_at = 0.0
        self._route_overflow = False
        self._lock = threading.Lock()

    def begin_request(self) -> None:
        with self._lock:
            self.total_requests += 1
            self.in_flight += 1

    def finish_request(
        self,
        *,
        method: str,
        route: str,
        status: int,
        duration_ms: float,
        error_code: Optional[str],
    ) -> None:
        route_label = f"{method} {route}"
        with self._lock:
            self.in_flight = max(0, self.in_flight - 1)
            self.by_method[method] += 1
            self.by_status[str(status)] += 1
            self.latencies_ms.append(duration_ms)
            if route_label in self.route_counts or len(self.route_counts) < _ROUTE_CAPACITY:
                self.route_counts[route_label] += 1
            else:
                self._route_overflow = True
                self.route_counts[f"{method} <other>"] += 1
            if error_code:
                self.error_codes[error_code] += 1

    def record_loop_lag(self, lag_ms: float) -> None:
        with self._lock:
            self.loop_lag_ms.append(max(0.0, lag_ms))

    def resources(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            cached = dict(self.last_resource)
            observed_at = self._resource_observed_at
        if cached and now - observed_at < self.resource_cache_seconds:
            return cached
        current = _read_process_resources()
        with self._lock:
            self.last_resource = current
            self._resource_observed_at = now
        return dict(current)

    def current_loop_lag(self) -> Optional[float]:
        with self._lock:
            return self.loop_lag_ms[-1] if self.loop_lag_ms else None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            latencies = list(self.latencies_ms)
            loop_lags = list(self.loop_lag_ms)
            by_method = dict(sorted(self.by_method.items()))
            by_status = dict(sorted(self.by_status.items(), key=lambda item: int(item[0])))
            error_codes = dict(self.error_codes.most_common())
            routes = [
                {"route": route, "count": count}
                for route, count in self.route_counts.most_common(25)
            ]
            total_requests = self.total_requests
            in_flight = self.in_flight
            route_overflow = self._route_overflow
        resources = self.resources()
        return {
            "status": "ok",
            "startedAt": datetime.fromtimestamp(self.started_at, tz=timezone.utc).isoformat(),
            "uptimeSeconds": round(time.monotonic() - self.started_monotonic, 3),
            "requests": {
                "total": total_requests,
                "inFlight": in_flight,
                "byMethod": by_method,
                "byStatus": by_status,
                "errorCodes": error_codes,
                "routeCardinalityCapped": route_overflow,
            },
            "latencyMs": {
                "sampleCount": len(latencies),
                "capacity": _LATENCY_CAPACITY,
                "p50": _rounded(_percentile(latencies, 0.50)),
                "p95": _rounded(_percentile(latencies, 0.95)),
                "p99": _rounded(_percentile(latencies, 0.99)),
                "max": _rounded(max(latencies) if latencies else None),
            },
            "eventLoop": {
                "intervalMs": round(self.loop_interval_seconds * 1000, 3),
                "sampleCount": len(loop_lags),
                "lagMs": {
                    "p50": _rounded(_percentile(loop_lags, 0.50)),
                    "p95": _rounded(_percentile(loop_lags, 0.95)),
                    "p99": _rounded(_percentile(loop_lags, 0.99)),
                    "max": _rounded(max(loop_lags) if loop_lags else None),
                },
            },
            "resources": resources,
            "topRoutes": routes,
        }


class _EventLoopLagSampler:
    def __init__(self, state: TelemetryState) -> None:
        self._state = state
        self._task: Optional[asyncio.Task[None]] = None

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._run(), name="telemetry-loop-lag")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        finally:
            self._task = None

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        interval = self._state.loop_interval_seconds
        next_tick = loop.time() + interval
        while True:
            await asyncio.sleep(max(0.0, next_tick - loop.time()))
            observed = loop.time()
            lag_ms = max(0.0, (observed - next_tick) * 1000.0)
            self._state.record_loop_lag(lag_ms)
            # Refresh resources even when no HTTP traffic arrives.
            self._state.resources()
            next_tick = observed + interval


def _error_code_from_exception(exc: StarletteHTTPException) -> str:
    detail = exc.detail
    if isinstance(detail, dict):
        code = detail.get("error_code")
        if isinstance(code, str) and code:
            return code
    if exc.status_code == 404:
        return "NOT_FOUND"
    return f"HTTP_{exc.status_code}"


class ObservabilityMiddleware:
    """Pure-ASGI middleware that adds request IDs and records aggregate telemetry."""

    def __init__(self, app: ASGIApp, *, state: TelemetryState, log_requests: bool) -> None:
        self.app = app
        self.state = state
        self.log_requests = log_requests

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()
        self.state.begin_request()
        state_dict: MutableMapping[str, Any] = scope.setdefault("state", {})
        incoming = dict(scope.get("headers") or []).get(b"x-request-id", b"")
        request_id = valid_request_id(incoming.decode("latin-1", errors="ignore"))
        request_id = request_id or uuid.uuid4().hex
        state_dict["request_id"] = request_id
        status = 500
        response_started = False

        async def send_with_request_id(message: Message) -> None:
            nonlocal status, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status = int(message.get("status", 500))
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        except asyncio.CancelledError:
            if not response_started:
                status = 499
            raise
        except Exception:
            if not response_started:
                status = 500
            raise
        finally:
            duration_ms = (time.perf_counter() - started) * 1000.0
            route = getattr(scope.get("route"), "path", None) or "<unmatched>"
            method = str(scope.get("method", "UNKNOWN"))
            error_code = state_dict.get("api_error_code")
            if status >= 400 and not error_code:
                error_code = f"HTTP_{status}"
            self.state.finish_request(
                method=method,
                route=route,
                status=status,
                duration_ms=duration_ms,
                error_code=error_code if isinstance(error_code, str) else None,
            )
            if self.log_requests:
                resource = self.state.resources()
                logger.info(
                    json.dumps(
                        {
                            "event": "http_request",
                            "requestId": request_id,
                            "method": method,
                            "route": route,
                            "status": status,
                            "durationMs": round(duration_ms, 3),
                            "errorCode": error_code,
                            "inFlight": max(0, self.state.in_flight),
                            "rssMiB": (
                                round(resource["processRssBytes"] / (1024 * 1024), 1)
                                if resource.get("processRssBytes")
                                else None
                            ),
                            "eventLoopLagMs": _rounded(self.state.current_loop_lag()),
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                )


def _install_exception_handlers(app: FastAPI) -> None:
    async def http_error_handler(
        request: Request, exc: StarletteHTTPException
    ) -> Response:
        request.state.api_error_code = _error_code_from_exception(exc)
        return await http_exception_handler(request, exc)

    async def validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        request.state.api_error_code = "REQUEST_VALIDATION_ERROR"
        return await request_validation_exception_handler(request, exc)

    async def unhandled_error_handler(request: Request, _exc: Exception) -> Response:
        request.state.api_error_code = "INTERNAL_ERROR"
        # Do not include exception text: it could contain user input or credentials.
        logger.error("Unhandled API exception type=%s", type(_exc).__name__)
        return PlainTextResponse("Internal Server Error", status_code=500)

    app.add_exception_handler(StarletteHTTPException, http_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(Exception, unhandled_error_handler)


def _snapshot_response(request: Request) -> dict[str, Any]:
    state: TelemetryState = request.app.state.telemetry
    return state.snapshot()


def install_telemetry(app: FastAPI) -> None:
    """Install telemetry once for an application factory result."""

    if getattr(app.state, "telemetry_installed", False):
        return
    if not _env_bool("TELEMETRY_ENABLED", True):
        app.state.telemetry_installed = False
        return

    state = TelemetryState(
        loop_interval_seconds=_env_float("TELEMETRY_LOOP_INTERVAL_SECONDS", 0.5),
        resource_cache_seconds=_env_float("TELEMETRY_RESOURCE_CACHE_SECONDS", 5.0),
    )
    sampler = _EventLoopLagSampler(state)
    app.state.telemetry = state
    app.state.telemetry_installed = True
    app.add_middleware(
        ObservabilityMiddleware,
        state=state,
        log_requests=_env_bool("TELEMETRY_LOG_REQUESTS", True),
    )
    _install_exception_handlers(app)

    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def telemetry_lifespan(application: FastAPI):
        await sampler.start()
        try:
            async with original_lifespan(application):
                yield
        finally:
            await sampler.stop()

    app.router.lifespan_context = telemetry_lifespan

    if _env_bool("TELEMETRY_EXPOSE_ENDPOINT", True):
        from app.api.deps import require_roles

        @app.get(
            "/internal/observability",
            tags=["infra"],
            summary="管理员查看进程内脱敏运行指标",
        )
        def observability_snapshot(
            request: Request,
            _current=Depends(require_roles("admin")),
        ) -> dict[str, Any]:
            return _snapshot_response(request)
