"""独立异步导出 worker。

用法（在 backend 目录、加载与 Web 进程相同的环境变量后）::

    ./.venv/bin/python -m app.export_worker --concurrency 2
    ./.venv/bin/python -m app.export_worker --once --concurrency 4

多实例部署要求数据库与 ``EXPORT_JOB_DIR`` 均为共享资源。worker 不读取或输出
凭据；数据库领取条件带租约与 claim token，同一任务同一时刻仅一个执行者。
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from app.config import load_app_env

load_app_env()

from app.api.deps import get_engine, get_storage_service  # noqa: E402
from app.services.export_job_service import (  # noqa: E402
    ExportJobService,
    run_cleanup_loop,
)
from app.services.transfer_service import get_transfer_limits  # noqa: E402


def _worker_loop(
    service: ExportJobService,
    *,
    stop: threading.Event,
    once: bool,
    poll_seconds: float,
    worker_id: str,
) -> None:
    while not stop.is_set():
        processed = service.process_one(worker_id)
        if processed is not None:
            continue
        if once:
            return
        stop.wait(max(1.0, poll_seconds))


def _cleanup_interval_from_env() -> float:
    try:
        return max(0.05, float(os.getenv("EXPORT_JOB_CLEANUP_INTERVAL_SECONDS", "300")))
    except (TypeError, ValueError):
        return 300.0


def run(
    *,
    concurrency: int,
    once: bool,
    poll_seconds: float,
    cleanup_interval_seconds: float | None = None,
) -> int:
    limits = get_transfer_limits()
    service = ExportJobService(get_engine(), get_storage_service(), limits)
    # Startup cleanup happens exactly once.  A long-running worker then owns a
    # single periodic coordinator, independent of task concurrency and without
    # adding cleanup work to every claim poll.
    service.cleanup_expired()
    stop = threading.Event()
    base = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    cleanup_thread: threading.Thread | None = None

    def handle_signal(_signum: int, _frame: object) -> None:
        stop.set()

    signal.signal(signal.SIGINT, handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, handle_signal)

    if not once:
        cleanup_thread = threading.Thread(
            target=run_cleanup_loop,
            kwargs={
                "service": service,
                "stop": stop,
                "interval_seconds": (
                    cleanup_interval_seconds
                    if cleanup_interval_seconds is not None
                    else _cleanup_interval_from_env()
                ),
            },
            name="export-cleanup-coordinator",
            daemon=False,
        )
        cleanup_thread.start()
    try:
        with ThreadPoolExecutor(
            max_workers=max(1, concurrency), thread_name_prefix="export-worker"
        ) as pool:
            futures = [
                pool.submit(
                    _worker_loop,
                    service,
                    stop=stop,
                    once=once,
                    poll_seconds=poll_seconds,
                    worker_id=f"{base}:{index}",
                )
                for index in range(max(1, concurrency))
            ]
            for future in futures:
                future.result()
    finally:
        stop.set()
        if cleanup_thread is not None:
            cleanup_thread.join(timeout=max(2.0, poll_seconds + 1.0))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="持久化异步导出 worker")
    parser.add_argument("--concurrency", type=int, default=1, help="同一进程的并发生成数，默认 1")
    parser.add_argument("--once", action="store_true", help="处理完当前可领取任务后退出")
    parser.add_argument("--poll-seconds", type=float, default=5.0, help="空闲轮询间隔")
    parser.add_argument(
        "--cleanup-interval-seconds",
        type=float,
        default=None,
        help="常驻进程过期清理间隔；默认读取 EXPORT_JOB_CLEANUP_INTERVAL_SECONDS 或 300 秒",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return run(
        concurrency=max(1, args.concurrency),
        once=args.once,
        poll_seconds=max(1.0, args.poll_seconds),
        cleanup_interval_seconds=(
            max(0.05, args.cleanup_interval_seconds)
            if args.cleanup_interval_seconds is not None
            else None
        ),
    )


if __name__ == "__main__":
    raise SystemExit(main())
