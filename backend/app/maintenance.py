"""Explicit attachment maintenance and offline backup/restore CLI.

Examples (never paste real credentials into command output)::

    python -m app.maintenance inventory \
      --database /secure/offline/homework.db \
      --storage-backend local --storage-dir /secure/offline/uploaded_files

    python -m app.maintenance inventory ... \
      --execute --confirm-delete

    python -m app.maintenance backup create \
      --database /secure/offline/homework.db \
      --storage-dir /secure/offline/uploaded_files \
      --output /secure/backups/homework-20261214-120000 \
      --confirm-quiesced

Commands do not call ``load_app_env``.  Database and storage locations must be
provided explicitly or through the process environment by the operator.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Optional

from app.adapters.storage_service import LocalDiskStorageService, MinioStorageService
from app.db import create_db_engine, create_session_factory
from app.repository import Repository
from app.services.maintenance_backup import (
    BackupError,
    backup_create,
    backup_restore,
    backup_verify,
)
from app.services.maintenance_service import (
    MaintenanceQueue,
    run_inventory,
    run_pending_tasks,
)

__all__ = ["main"]


def _emit(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def _sqlite_url(path: str) -> str:
    resolved = Path(path).expanduser().resolve()
    return f"sqlite+pysqlite:///{resolved}"


def _database_url(args: argparse.Namespace) -> str:
    explicit = getattr(args, "database_url", None)
    database = getattr(args, "database", None)
    if explicit and database:
        raise ValueError("--database 与 --database-url 不能同时使用")
    if explicit:
        return str(explicit)
    if database:
        return _sqlite_url(str(database))
    raise ValueError("必须显式提供 --database 或 --database-url")


def _storage(args: argparse.Namespace) -> Any:
    backend = str(getattr(args, "storage_backend", "local"))
    if backend == "local":
        directory = getattr(args, "storage_dir", None)
        if not directory:
            raise ValueError("本地盘点必须显式提供 --storage-dir")
        return LocalDiskStorageService(str(directory))
    if backend == "minio":
        if not (
            getattr(args, "minio_endpoint", None) or os.getenv("MINIO_ENDPOINT", "").strip()
        ):
            raise ValueError("MinIO 模式必须显式提供 --minio-endpoint 或 MINIO_ENDPOINT")
        if not (
            getattr(args, "minio_bucket", None) or os.getenv("MINIO_BUCKET", "").strip()
        ):
            raise ValueError("MinIO 模式必须显式提供 --minio-bucket 或 MINIO_BUCKET")
        if not os.getenv("MINIO_ACCESS_KEY", "").strip() or not os.getenv(
            "MINIO_SECRET_KEY", ""
        ).strip():
            raise ValueError("MinIO 模式必须通过进程环境提供访问凭据，CLI 不接收明文凭据参数")
        kwargs: dict[str, Any] = {}
        if getattr(args, "minio_endpoint", None):
            kwargs["endpoint"] = str(args.minio_endpoint)
        if getattr(args, "minio_bucket", None):
            kwargs["bucket"] = str(args.minio_bucket)
        secure = getattr(args, "minio_secure", None)
        if secure is not None:
            kwargs["secure"] = bool(secure)
        return MinioStorageService(**kwargs)
    raise ValueError("--storage-backend 只支持 local 或 minio")


def _repository(args: argparse.Namespace):
    engine = create_db_engine(_database_url(args))
    session = create_session_factory(engine)()
    return engine, session, Repository(session)


def _add_database_options(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--database", help="SQLite 数据库文件路径（显式传参，不读取 .env）")
    group.add_argument("--database-url", help="显式 SQLAlchemy 数据库连接串（不要写入日志）")


def _add_storage_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--storage-backend",
        choices=("local", "minio"),
        default="local",
        help="对象存储类型；默认 local",
    )
    parser.add_argument("--storage-dir", help="LocalDisk 存储根目录")
    parser.add_argument("--minio-endpoint", help="MinIO endpoint；凭据仅从进程环境读取")
    parser.add_argument("--minio-bucket", help="MinIO bucket")
    parser.add_argument(
        "--minio-secure",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="MinIO 是否使用 TLS",
    )


def _add_retention_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--retention-seconds",
        type=int,
        default=None,
        help="孤立对象最短保留秒数；默认 MAINTENANCE_ORPHAN_RETENTION_SECONDS 或 86400",
    )
    parser.add_argument("--limit", type=int, default=500, help="本次最多处理任务数")


def _inventory_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser("inventory", help="盘点附件并默认 dry-run")
    _add_database_options(parser)
    _add_storage_options(parser)
    _add_retention_options(parser)
    parser.add_argument("--state-db", help="独立维护任务状态库路径")
    parser.add_argument("--execute", action="store_true", help="入队并执行符合条件任务")
    parser.add_argument(
        "--confirm-delete",
        action="store_true",
        help="与 --execute 同用，明确确认允许回收孤立对象",
    )


def _tasks_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser("tasks", help="查看或重试已有持久化清理任务")
    task_commands = parser.add_subparsers(dest="tasks_command", required=True)
    list_parser = task_commands.add_parser("list", help="列出未完成任务")
    list_parser.add_argument("--state-db", help="独立维护任务状态库路径")
    list_parser.add_argument("--limit", type=int, default=500)
    list_parser.add_argument("--include-completed", action="store_true")
    run_parser = task_commands.add_parser("run", help="执行到期任务；默认 dry-run")
    _add_database_options(run_parser)
    _add_storage_options(run_parser)
    _add_retention_options(run_parser)
    run_parser.add_argument("--state-db", help="独立维护任务状态库路径")
    run_parser.add_argument("--execute", action="store_true")
    run_parser.add_argument("--confirm-delete", action="store_true")


def _schedule_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser("schedule", help="前台定时盘点并重试任务（不自建系统服务）")
    _add_database_options(parser)
    _add_storage_options(parser)
    _add_retention_options(parser)
    parser.add_argument("--state-db", help="独立维护任务状态库路径")
    parser.add_argument("--interval-seconds", type=float, default=3600.0)
    parser.add_argument("--max-iterations", type=int, default=0, help="0 表示一直运行")
    parser.add_argument("--confirm-delete", action="store_true")


def _backup_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser("backup", help="离线 SQLite+附件备份、校验和隔离恢复")
    commands = parser.add_subparsers(dest="backup_command", required=True)

    create = commands.add_parser("create", help="创建新的隔离备份目录")
    create.add_argument("--database", required=True, help="SQLite 数据库文件路径")
    _add_storage_options(create)
    create.add_argument("--output", required=True, help="必须不存在的备份目录")
    create.add_argument(
        "--confirm-quiesced",
        action="store_true",
        help="确认业务写入和在途上传/导出均已暂停",
    )

    verify = commands.add_parser("verify", help="只读校验备份")
    verify.add_argument("--backup", required=True)

    restore = commands.add_parser("restore", help="恢复到必须不存在的新目录")
    restore.add_argument("--backup", required=True)
    restore.add_argument("--target", required=True)
    restore.add_argument(
        "--confirm-isolated-restore",
        action="store_true",
        help="确认目标是全新隔离目录，且不会覆盖现有数据库/附件",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="附件生命周期、清理任务与离线恢复工具")
    commands = parser.add_subparsers(dest="command", required=True)
    _inventory_parser(commands)
    _tasks_parser(commands)
    _schedule_parser(commands)
    _backup_parser(commands)
    return parser


def _run_inventory_command(args: argparse.Namespace) -> None:
    if args.execute and not args.confirm_delete:
        raise PermissionError("--execute 必须与 --confirm-delete 同时使用")
    engine, session, repository = _repository(args)
    try:
        report = run_inventory(
            repository=repository,
            storage=_storage(args),
            queue=MaintenanceQueue(args.state_db),
            retention_seconds=args.retention_seconds,
            execute=args.execute,
            confirm_delete=args.confirm_delete,
            limit=args.limit,
        )
        _emit(report.as_dict())
    finally:
        session.close()
        engine.dispose()


def _run_tasks_command(args: argparse.Namespace) -> None:
    queue = MaintenanceQueue(args.state_db)
    if args.tasks_command == "list":
        _emit({"jobs": queue.list_jobs(include_completed=args.include_completed, limit=args.limit)})
        return
    if args.execute and not args.confirm_delete:
        raise PermissionError("--execute 必须与 --confirm-delete 同时使用")
    engine, session, repository = _repository(args)
    try:
        report = run_pending_tasks(
            repository=repository,
            storage=_storage(args),
            queue=queue,
            retention_seconds=args.retention_seconds,
            execute=args.execute,
            confirm_delete=args.confirm_delete,
            limit=args.limit,
        )
        _emit(report.as_dict())
    finally:
        session.close()
        engine.dispose()


def _run_schedule_command(args: argparse.Namespace) -> None:
    if not args.confirm_delete:
        raise PermissionError("定时清理必须显式提供 --confirm-delete")
    if args.interval_seconds <= 0:
        raise ValueError("--interval-seconds 必须大于 0")
    iteration = 0
    while True:
        engine, session, repository = _repository(args)
        try:
            report = run_inventory(
                repository=repository,
                storage=_storage(args),
                queue=MaintenanceQueue(args.state_db),
                retention_seconds=args.retention_seconds,
                execute=True,
                confirm_delete=True,
                limit=args.limit,
            )
            payload = report.as_dict()
            payload["iteration"] = iteration + 1
            payload["scheduledAt"] = time.time()
            _emit(payload)
        finally:
            session.close()
            engine.dispose()
        iteration += 1
        if args.max_iterations and iteration >= args.max_iterations:
            break
        time.sleep(args.interval_seconds)


def _run_backup_command(args: argparse.Namespace) -> None:
    if args.backup_command == "create":
        result = backup_create(
            database_path=args.database,
            storage=_storage(args),
            output_dir=args.output,
            confirm_quiesced=args.confirm_quiesced,
        )
        _emit(result)
        return
    if args.backup_command == "verify":
        _emit(backup_verify(args.backup).as_dict())
        return
    if args.backup_command == "restore":
        result = backup_restore(
            backup_dir=args.backup,
            target_dir=args.target,
            confirm_isolated_restore=args.confirm_isolated_restore,
        )
        _emit(result)
        return
    raise ValueError("未知备份子命令")


def main(argv: Optional[list[str]] = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "inventory":
            _run_inventory_command(args)
        elif args.command == "tasks":
            _run_tasks_command(args)
        elif args.command == "schedule":
            _run_schedule_command(args)
        elif args.command == "backup":
            _run_backup_command(args)
        else:  # pragma: no cover - argparse enforces this
            parser.error("未知命令")
    except (BackupError, PermissionError, ValueError, FileNotFoundError) as exc:
        print(f"maintenance error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
