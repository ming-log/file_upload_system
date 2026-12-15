"""持久化异步导出任务、租约领取、进度与一次性下载凭据。

扩展表在第一次实际使用导出功能时创建，不挂到业务 ORM 元数据，也不在应用导入或
启动阶段执行 DDL。默认数据库仍是现有 SQLAlchemy 数据库；多实例部署必须让各进程
连接同一数据库，并共享 ``EXPORT_JOB_DIR``（未配置时使用导出临时目录下的 ``jobs``）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import shutil
import socket
import tempfile
import threading
import time
import uuid
import weakref
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import HTTPException
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    and_,
    delete,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.adapters.storage_service import StorageService
from app.api.access import require_manage_assignment, require_manage_course
from app.api.deps import CurrentUser
from app.core.clock import now_cn_naive
from app.core.errors import ErrorCode
from app.db import create_session_factory
from app.repository import Repository
from app.services.submission_export_service import (
    ExportArtifact,
    ExportBuildCancelled,
    ExportBuildError,
    SubmissionExportService,
)
from app.services.transfer_service import TransferLimits

__all__ = [
    "ExportDownload",
    "ExportJobError",
    "ExportJobService",
    "ExportJobStore",
    "run_cleanup_loop",
    "schedule_inline_export_jobs",
]

logger = logging.getLogger(__name__)
_SCHEMA_LOCK = threading.RLock()
_SCHEMA_READY_ENGINES: weakref.WeakSet[Engine] = weakref.WeakSet()
_METADATA = MetaData()

_EXPORT_JOBS = Table(
    "export_jobs",
    _METADATA,
    Column("id", String(32), primary_key=True),
    Column("owner_id", String(36), nullable=False),
    Column("owner_role", String(16), nullable=False),
    Column("scope_type", String(16), nullable=False),
    Column("scope_id", String(36), nullable=False),
    Column("scope_name", String(255), nullable=False),
    Column("export_type", String(16), nullable=False),
    Column("status", String(20), nullable=False),
    Column("progress", Integer, nullable=False, default=0),
    Column("files_total", Integer, nullable=False, default=0),
    Column("files_done", Integer, nullable=False, default=0),
    Column("missing_count", Integer, nullable=False, default=0),
    Column("attempt", Integer, nullable=False, default=0),
    Column("max_attempts", Integer, nullable=False, default=3),
    Column("next_attempt_at", DateTime, nullable=True),
    Column("worker_id", String(160), nullable=True),
    Column("claim_token", String(64), nullable=True),
    Column("lease_expires_at", DateTime, nullable=True),
    Column("heartbeat_at", DateTime, nullable=True),
    Column("cancel_requested", Boolean, nullable=False, default=False),
    Column("error_code", String(64), nullable=True),
    Column("error_message", Text, nullable=True),
    Column("artifact_path", Text, nullable=True),
    Column("artifact_filename", String(255), nullable=True),
    Column("artifact_media_type", String(128), nullable=True),
    Column("artifact_bytes", Integer, nullable=True),
    Column("result_json", Text, nullable=True),
    Column("created_at", DateTime, nullable=False),
    Column("updated_at", DateTime, nullable=False),
    Column("started_at", DateTime, nullable=True),
    Column("finished_at", DateTime, nullable=True),
    Column("expires_at", DateTime, nullable=True),
)
Index("ix_export_jobs_owner_created", _EXPORT_JOBS.c.owner_id, _EXPORT_JOBS.c.created_at)
Index("ix_export_jobs_claim", _EXPORT_JOBS.c.status, _EXPORT_JOBS.c.lease_expires_at)
Index("ix_export_jobs_expiry", _EXPORT_JOBS.c.status, _EXPORT_JOBS.c.expires_at)

_EXPORT_DOWNLOAD_TOKENS = Table(
    "export_job_download_tokens",
    _METADATA,
    Column("token_hash", String(64), primary_key=True),
    Column("job_id", String(32), nullable=False),
    Column("owner_id", String(36), nullable=False),
    Column("created_at", DateTime, nullable=False),
    Column("expires_at", DateTime, nullable=False),
    Column("used_at", DateTime, nullable=True),
)
Index("ix_export_tokens_job", _EXPORT_DOWNLOAD_TOKENS.c.job_id)
Index("ix_export_tokens_expiry", _EXPORT_DOWNLOAD_TOKENS.c.expires_at)

_ACTIVE_STATUSES = ("queued", "retrying", "running")
_CANCELABLE_STATUSES = ("queued", "retrying", "running")
_RETRYABLE_STATUSES = ("failed", "cancelled", "expired", "partial")
_DOWNLOADABLE_STATUSES = ("succeeded", "partial")


class ExportJobError(Exception):
    """无需依赖 FastAPI 的任务状态错误。"""

    def __init__(self, code: str, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class ExportDownload:
    def __init__(
        self,
        *,
        path: str,
        filename: str,
        media_type: str,
        expires_at: datetime,
    ) -> None:
        self.path = path
        self.filename = filename
        self.media_type = media_type
        self.expires_at = expires_at


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float, *, minimum: float = 0.1) -> float:
    try:
        return max(minimum, float(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


def _json_dump(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _json_load(value: object, fallback: object) -> Any:
    if not isinstance(value, str) or not value:
        return fallback
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return fallback


def _row_dict(row: Any) -> dict[str, Any]:
    return dict(row._mapping)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat(timespec="seconds") if value is not None else None


def _safe_download_filename(value: str, extension: str) -> str:
    cleaned = (value or "export").replace("\\", "_").replace("/", "_")
    for bad in ('\x00', '\r', '\n', ':', '*', '?', '"', '<', '>', '|'):
        cleaned = cleaned.replace(bad, "_")
    cleaned = cleaned.strip(". ")[:180] or "export"
    if not cleaned.lower().endswith(extension):
        cleaned += extension
    return cleaned


def _sanitize_missing(items: tuple[dict[str, Any], ...] | list[dict[str, Any]]) -> list[dict[str, Any]]:
    allowed = {
        "assignment",
        "studentId",
        "file",
        "archivePath",
        "reason",
        "expectedBytes",
        "actualBytes",
    }
    return [
        {key: value for key, value in item.items() if key in allowed}
        for item in items
    ]


class ExportJobStore:
    """SQL 持久化队列。所有领取/完成操作都带 claim_token 条件，支持多进程竞争。"""

    def __init__(
        self,
        engine: Engine,
        *,
        export_root: str | Path,
        retention_hours: int | None = None,
    ) -> None:
        self.engine = engine
        self.export_root = Path(export_root).resolve()
        self.retention_hours = retention_hours or _env_int(
            "EXPORT_JOB_RETENTION_HOURS", 72
        )
        self._schema_ready = False

    def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        with _SCHEMA_LOCK:
            if self._schema_ready:
                return
            # Every request constructs a short-lived ExportJobStore.  Keep the
            # lazy DDL probe process-wide per Engine/URL so list polling does not
            # inspect sqlite_master/table_info and execute CREATE IF NOT EXISTS
            # checks on every request.  Other processes still probe once on
            # their first use, and the CREATE retry below handles a concurrent
            # first-use race.
            if self.engine in _SCHEMA_READY_ENGINES:
                self.export_root.mkdir(parents=True, exist_ok=True, mode=0o700)
                self._schema_ready = True
                return
            from sqlalchemy import inspect

            required = set(_METADATA.tables)
            for attempt in range(8):
                try:
                    _METADATA.create_all(self.engine, checkfirst=True)
                    break
                except OperationalError:
                    # 多进程首次使用可能同时建表/建索引。只要另一进程已把全部表建好，
                    # 本次即可继续；否则短暂退避后重试，避免把正常启动竞争暴露给用户。
                    if required.issubset(set(inspect(self.engine).get_table_names())):
                        break
                    if attempt == 7:
                        raise
                    time.sleep(0.05 * (attempt + 1))
            self.export_root.mkdir(parents=True, exist_ok=True, mode=0o700)
            _SCHEMA_READY_ENGINES.add(self.engine)
            self._schema_ready = True

    def _begin(self) -> Any:
        self.ensure_schema()
        connection = self.engine.connect()
        return connection

    def _prepare(self, connection: Any) -> None:
        if self.engine.dialect.name == "sqlite":
            connection.exec_driver_sql("PRAGMA busy_timeout=5000")

    def create_job(
        self,
        *,
        owner: CurrentUser,
        scope_type: str,
        scope_id: str,
        scope_name: str,
        export_type: str,
    ) -> dict[str, Any]:
        now = now_cn_naive()
        job_id = uuid.uuid4().hex
        max_attempts = _env_int("EXPORT_JOB_MAX_ATTEMPTS", 3)
        with self._begin() as connection:
            self._prepare(connection)
            connection.execute(
                _EXPORT_JOBS.insert().values(
                    id=job_id,
                    owner_id=owner.user_id,
                    owner_role=owner.role,
                    scope_type=scope_type,
                    scope_id=scope_id,
                    scope_name=scope_name[:255],
                    export_type=export_type,
                    status="queued",
                    progress=0,
                    files_total=0,
                    files_done=0,
                    missing_count=0,
                    attempt=0,
                    max_attempts=max_attempts,
                    cancel_requested=False,
                    created_at=now,
                    updated_at=now,
                )
            )
            connection.commit()
        job = self.get_job(job_id)
        assert job is not None
        return job

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._begin() as connection:
            self._prepare(connection)
            row = connection.execute(
                select(_EXPORT_JOBS).where(_EXPORT_JOBS.c.id == job_id)
            ).first()
            return _row_dict(row) if row is not None else None

    def get_owned_job(self, job_id: str, owner_id: str) -> dict[str, Any] | None:
        with self._begin() as connection:
            self._prepare(connection)
            row = connection.execute(
                select(_EXPORT_JOBS).where(
                    _EXPORT_JOBS.c.id == job_id,
                    _EXPORT_JOBS.c.owner_id == owner_id,
                )
            ).first()
            return _row_dict(row) if row is not None else None

    def list_jobs(
        self,
        *,
        owner_id: str,
        status: str | None,
        page: int,
        page_size: int,
    ) -> dict[str, Any]:
        conditions = [_EXPORT_JOBS.c.owner_id == owner_id]
        if status:
            conditions.append(_EXPORT_JOBS.c.status == status)
        with self._begin() as connection:
            self._prepare(connection)
            total = int(
                connection.execute(
                    select(func.count()).select_from(_EXPORT_JOBS).where(*conditions)
                ).scalar_one()
            )
            rows = connection.execute(
                select(_EXPORT_JOBS)
                .where(*conditions)
                .order_by(_EXPORT_JOBS.c.created_at.desc(), _EXPORT_JOBS.c.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            ).all()
        page_count = max(1, (total + page_size - 1) // page_size)
        return {
            "items": [_row_dict(row) for row in rows],
            "total": total,
            "page": page,
            "pageSize": page_size,
            "pageCount": page_count,
        }

    def has_claimable(self) -> bool:
        now = now_cn_naive()
        conditions = or_(
            _EXPORT_JOBS.c.status == "queued",
            and_(
                _EXPORT_JOBS.c.status == "retrying",
                or_(
                    _EXPORT_JOBS.c.next_attempt_at.is_(None),
                    _EXPORT_JOBS.c.next_attempt_at <= now,
                ),
            ),
            and_(
                _EXPORT_JOBS.c.status == "running",
                _EXPORT_JOBS.c.lease_expires_at.is_not(None),
                _EXPORT_JOBS.c.lease_expires_at < now,
            ),
        )
        with self._begin() as connection:
            self._prepare(connection)
            row = connection.execute(
                select(_EXPORT_JOBS.c.id).where(
                    conditions,
                    _EXPORT_JOBS.c.cancel_requested.is_(False),
                    or_(
                        _EXPORT_JOBS.c.expires_at.is_(None),
                        _EXPORT_JOBS.c.expires_at > now,
                    ),
                ).limit(1)
            ).first()
            return row is not None

    def claim_next(self, *, worker_id: str, lease_seconds: float) -> dict[str, Any] | None:
        now = now_cn_naive()
        claimable = or_(
            _EXPORT_JOBS.c.status == "queued",
            and_(
                _EXPORT_JOBS.c.status == "retrying",
                or_(
                    _EXPORT_JOBS.c.next_attempt_at.is_(None),
                    _EXPORT_JOBS.c.next_attempt_at <= now,
                ),
            ),
            and_(
                _EXPORT_JOBS.c.status == "running",
                _EXPORT_JOBS.c.lease_expires_at.is_not(None),
                _EXPORT_JOBS.c.lease_expires_at < now,
            ),
        )
        eligible = and_(
            claimable,
            _EXPORT_JOBS.c.cancel_requested.is_(False),
            or_(
                _EXPORT_JOBS.c.expires_at.is_(None),
                _EXPORT_JOBS.c.expires_at > now,
            ),
        )
        token = secrets.token_hex(32)
        lease_until = now + timedelta(seconds=max(5.0, lease_seconds))
        for _attempt in range(16):
            with self._begin() as connection:
                self._prepare(connection)
                # An UPDATE ... WHERE id=(candidate subquery) still takes
                # SQLite's write lock even when the queue is empty.  Probe with
                # a covering read first so idle inline/worker polls cannot block
                # list readers; the compare-and-set UPDATE below remains atomic
                # under a race.  A concurrent winner can consume this candidate
                # between those statements, so retry against the next row.
                candidate = connection.execute(
                    select(_EXPORT_JOBS.c.id)
                    .where(eligible)
                    .order_by(_EXPORT_JOBS.c.created_at.asc(), _EXPORT_JOBS.c.id.asc())
                    .limit(1)
                ).scalar_one_or_none()
                if candidate is None:
                    return None
                result = connection.execute(
                    update(_EXPORT_JOBS)
                    .where(_EXPORT_JOBS.c.id == candidate, eligible)
                    .values(
                        status="running",
                        worker_id=worker_id[:160],
                        claim_token=token,
                        lease_expires_at=lease_until,
                        heartbeat_at=now,
                        attempt=_EXPORT_JOBS.c.attempt + 1,
                        progress=2,
                        error_code=None,
                        error_message=None,
                        next_attempt_at=None,
                        started_at=func.coalesce(_EXPORT_JOBS.c.started_at, now),
                        updated_at=now,
                    )
                )
                connection.commit()
                if result.rowcount:
                    row = connection.execute(
                        select(_EXPORT_JOBS).where(_EXPORT_JOBS.c.claim_token == token)
                    ).first()
                    return _row_dict(row) if row is not None else None
        return None

    def renew_claim(self, job_id: str, claim_token: str, lease_seconds: float) -> bool:
        now = now_cn_naive()
        with self._begin() as connection:
            self._prepare(connection)
            result = connection.execute(
                update(_EXPORT_JOBS)
                .where(
                    _EXPORT_JOBS.c.id == job_id,
                    _EXPORT_JOBS.c.claim_token == claim_token,
                    _EXPORT_JOBS.c.status == "running",
                    _EXPORT_JOBS.c.cancel_requested.is_(False),
                )
                .values(
                    heartbeat_at=now,
                    lease_expires_at=now + timedelta(seconds=max(5.0, lease_seconds)),
                    updated_at=now,
                )
            )
            connection.commit()
            return bool(result.rowcount)

    def update_progress(
        self,
        job_id: str,
        claim_token: str,
        *,
        progress: int,
        files_done: int | None = None,
        files_total: int | None = None,
        missing_count: int | None = None,
    ) -> bool:
        values: dict[str, Any] = {
            "progress": max(0, min(99, int(progress))),
            "updated_at": now_cn_naive(),
        }
        if files_done is not None:
            values["files_done"] = max(0, int(files_done))
        if files_total is not None:
            values["files_total"] = max(0, int(files_total))
        if missing_count is not None:
            values["missing_count"] = max(0, int(missing_count))
        with self._begin() as connection:
            self._prepare(connection)
            result = connection.execute(
                update(_EXPORT_JOBS)
                .where(
                    _EXPORT_JOBS.c.id == job_id,
                    _EXPORT_JOBS.c.claim_token == claim_token,
                    _EXPORT_JOBS.c.status == "running",
                    _EXPORT_JOBS.c.cancel_requested.is_(False),
                )
                .values(**values)
            )
            connection.commit()
            return bool(result.rowcount)

    def finish_succeeded(
        self,
        job_id: str,
        claim_token: str,
        *,
        artifact_path: str,
        artifact_filename: str,
        artifact_media_type: str,
        artifact_bytes: int,
        missing_count: int,
        files_done: int,
        files_total: int,
        result: dict[str, Any],
    ) -> bool:
        now = now_cn_naive()
        status = "partial" if missing_count > 0 else "succeeded"
        with self._begin() as connection:
            self._prepare(connection)
            result_row = connection.execute(
                update(_EXPORT_JOBS)
                .where(
                    _EXPORT_JOBS.c.id == job_id,
                    _EXPORT_JOBS.c.claim_token == claim_token,
                    _EXPORT_JOBS.c.status == "running",
                )
                .values(
                    status=status,
                    progress=100,
                    files_done=files_done,
                    files_total=files_total,
                    missing_count=missing_count,
                    error_code=None,
                    error_message=None,
                    artifact_path=artifact_path,
                    artifact_filename=artifact_filename,
                    artifact_media_type=artifact_media_type,
                    artifact_bytes=artifact_bytes,
                    result_json=_json_dump(result),
                    finished_at=now,
                    updated_at=now,
                    expires_at=now + timedelta(hours=self.retention_hours),
                    lease_expires_at=None,
                    claim_token=None,
                    next_attempt_at=None,
                )
            )
            connection.commit()
            return bool(result_row.rowcount)

    def finish_failed(
        self,
        job_id: str,
        claim_token: str,
        *,
        error_code: str,
        error_message: str,
        retryable: bool,
    ) -> bool:
        job = self.get_job(job_id)
        if job is None:
            return False
        now = now_cn_naive()
        attempt = int(job.get("attempt") or 0)
        max_attempts = int(job.get("max_attempts") or 1)
        will_retry = retryable and attempt < max_attempts
        status = "retrying" if will_retry else "failed"
        delay = min(60, max(2, 2 ** max(1, attempt)))
        with self._begin() as connection:
            self._prepare(connection)
            result = connection.execute(
                update(_EXPORT_JOBS)
                .where(
                    _EXPORT_JOBS.c.id == job_id,
                    _EXPORT_JOBS.c.claim_token == claim_token,
                    _EXPORT_JOBS.c.status == "running",
                )
                .values(
                    status=status,
                    error_code=error_code[:64],
                    error_message=(error_message or "导出失败")[:2000],
                    next_attempt_at=now + timedelta(seconds=delay) if will_retry else None,
                    finished_at=None if will_retry else now,
                    updated_at=now,
                    lease_expires_at=None,
                    claim_token=None,
                    worker_id=None,
                )
            )
            connection.commit()
            return bool(result.rowcount)

    def finish_cancelled(self, job_id: str, claim_token: str) -> bool:
        now = now_cn_naive()
        with self._begin() as connection:
            self._prepare(connection)
            result = connection.execute(
                update(_EXPORT_JOBS)
                .where(
                    _EXPORT_JOBS.c.id == job_id,
                    _EXPORT_JOBS.c.claim_token == claim_token,
                    _EXPORT_JOBS.c.status == "running",
                )
                .values(
                    status="cancelled",
                    cancel_requested=True,
                    progress=min(99, _EXPORT_JOBS.c.progress),
                    finished_at=now,
                    updated_at=now,
                    lease_expires_at=None,
                    claim_token=None,
                )
            )
            connection.commit()
            return bool(result.rowcount)

    def request_cancel(self, job_id: str, owner_id: str) -> dict[str, Any]:
        job = self.get_owned_job(job_id, owner_id)
        if job is None:
            raise ExportJobError("EXPORT_JOB_NOT_FOUND", "导出任务不存在", status_code=404)
        status = job["status"]
        if status not in _CANCELABLE_STATUSES:
            if status == "cancelled":
                return job
            raise ExportJobError(
                "EXPORT_JOB_NOT_CANCELLABLE",
                "当前任务状态不可取消",
                status_code=409,
            )
        now = now_cn_naive()
        with self._begin() as connection:
            self._prepare(connection)
            if status == "running":
                connection.execute(
                    update(_EXPORT_JOBS)
                    .where(
                        _EXPORT_JOBS.c.id == job_id,
                        _EXPORT_JOBS.c.owner_id == owner_id,
                        _EXPORT_JOBS.c.status == "running",
                    )
                    .values(cancel_requested=True, updated_at=now)
                )
            else:
                connection.execute(
                    update(_EXPORT_JOBS)
                    .where(
                        _EXPORT_JOBS.c.id == job_id,
                        _EXPORT_JOBS.c.owner_id == owner_id,
                        _EXPORT_JOBS.c.status.in_(("queued", "retrying")),
                    )
                    .values(
                        status="cancelled",
                        cancel_requested=True,
                        finished_at=now,
                        updated_at=now,
                        next_attempt_at=None,
                    )
                )
            connection.commit()
        updated = self.get_owned_job(job_id, owner_id)
        assert updated is not None
        return updated

    def retry_job(self, job_id: str, owner_id: str) -> dict[str, Any]:
        job = self.get_owned_job(job_id, owner_id)
        if job is None:
            raise ExportJobError("EXPORT_JOB_NOT_FOUND", "导出任务不存在", status_code=404)
        if job["status"] not in _RETRYABLE_STATUSES:
            raise ExportJobError(
                "EXPORT_JOB_NOT_RETRYABLE",
                "当前任务状态不可重试",
                status_code=409,
            )
        self._remove_artifact(job.get("artifact_path"))
        now = now_cn_naive()
        with self._begin() as connection:
            self._prepare(connection)
            connection.execute(
                update(_EXPORT_JOBS)
                .where(
                    _EXPORT_JOBS.c.id == job_id,
                    _EXPORT_JOBS.c.owner_id == owner_id,
                    _EXPORT_JOBS.c.status.in_(_RETRYABLE_STATUSES),
                )
                .values(
                    status="queued",
                    progress=0,
                    files_total=0,
                    files_done=0,
                    missing_count=0,
                    attempt=0,
                    next_attempt_at=None,
                    worker_id=None,
                    claim_token=None,
                    lease_expires_at=None,
                    heartbeat_at=None,
                    cancel_requested=False,
                    error_code=None,
                    error_message=None,
                    artifact_path=None,
                    artifact_filename=None,
                    artifact_media_type=None,
                    artifact_bytes=None,
                    result_json=None,
                    started_at=None,
                    finished_at=None,
                    expires_at=None,
                    updated_at=now,
                )
            )
            connection.commit()
        updated = self.get_owned_job(job_id, owner_id)
        assert updated is not None
        return updated

    def create_download_token(
        self,
        job: dict[str, Any],
        *,
        ttl_seconds: int | None = None,
    ) -> tuple[str, datetime]:
        now = now_cn_naive()
        if not self._artifact_available(job, now=now):
            raise ExportJobError(
                "EXPORT_ARTIFACT_UNAVAILABLE",
                "导出文件尚未生成、已过期或不可下载",
                status_code=409,
            )
        ttl = int(ttl_seconds or _env_int("EXPORT_JOB_DOWNLOAD_TOKEN_SECONDS", 120, minimum=15))
        expires_at = now + timedelta(seconds=max(15, ttl))
        raw = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        with self._begin() as connection:
            self._prepare(connection)
            connection.execute(
                delete(_EXPORT_DOWNLOAD_TOKENS).where(
                    _EXPORT_DOWNLOAD_TOKENS.c.job_id == job["id"],
                    or_(
                        _EXPORT_DOWNLOAD_TOKENS.c.used_at.is_not(None),
                        _EXPORT_DOWNLOAD_TOKENS.c.expires_at <= now,
                    ),
                )
            )
            connection.execute(
                _EXPORT_DOWNLOAD_TOKENS.insert().values(
                    token_hash=token_hash,
                    job_id=job["id"],
                    owner_id=job["owner_id"],
                    created_at=now,
                    expires_at=expires_at,
                )
            )
            connection.commit()
        return raw, expires_at

    def resolve_download_token(
        self,
        repository: Repository,
        raw_token: str,
    ) -> ExportDownload:
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        now = now_cn_naive()
        with self._begin() as connection:
            self._prepare(connection)
            token_row = connection.execute(
                select(_EXPORT_DOWNLOAD_TOKENS).where(
                    _EXPORT_DOWNLOAD_TOKENS.c.token_hash == token_hash
                )
            ).first()
            if token_row is None:
                raise ExportJobError("EXPORT_DOWNLOAD_INVALID", "下载凭据无效", status_code=404)
            token = _row_dict(token_row)
            if token["used_at"] is not None:
                raise ExportJobError("EXPORT_DOWNLOAD_USED", "下载凭据已使用", status_code=410)
            if token["expires_at"] <= now:
                raise ExportJobError("EXPORT_DOWNLOAD_EXPIRED", "下载凭据已过期", status_code=410)
            job = self.get_job(str(token["job_id"]))
            if job is None or job["owner_id"] != token["owner_id"]:
                raise ExportJobError("EXPORT_DOWNLOAD_INVALID", "下载凭据无效", status_code=404)
            self._authorize_job(repository, job)
            if self.archive_bypasses_job(repository, job):
                self.invalidate_job(str(job["id"]))
                raise ExportJobError(
                    "EXPORT_ARCHIVE_SUPERSEDED",
                    "作业已截止或归档，旧导出包已撤销，请下载正式归档包",
                    status_code=410,
                )
            if not self._artifact_available(job, now=now):
                raise ExportJobError(
                    "EXPORT_ARTIFACT_UNAVAILABLE",
                    "导出文件已过期或不可下载",
                    status_code=410,
                )
            consumed = connection.execute(
                update(_EXPORT_DOWNLOAD_TOKENS)
                .where(
                    _EXPORT_DOWNLOAD_TOKENS.c.token_hash == token_hash,
                    _EXPORT_DOWNLOAD_TOKENS.c.used_at.is_(None),
                    _EXPORT_DOWNLOAD_TOKENS.c.expires_at > now,
                )
                .values(used_at=now)
            )
            connection.commit()
            if not consumed.rowcount:
                raise ExportJobError("EXPORT_DOWNLOAD_USED", "下载凭据已使用", status_code=410)
        return ExportDownload(
            path=str(job["artifact_path"]),
            filename=str(job["artifact_filename"]),
            media_type=str(job["artifact_media_type"] or "application/octet-stream"),
            expires_at=token["expires_at"],
        )

    def _artifact_available(self, job: dict[str, Any], *, now: datetime | None = None) -> bool:
        now = now or now_cn_naive()
        if job.get("status") not in _DOWNLOADABLE_STATUSES:
            return False
        expires_at = job.get("expires_at")
        if not isinstance(expires_at, datetime) or expires_at <= now:
            return False
        path = job.get("artifact_path")
        return bool(path and os.path.isfile(str(path)))

    def _remove_artifact(self, path: str | None) -> None:
        if not path:
            return
        try:
            candidate = Path(str(path)).resolve()
            candidate.relative_to(self.export_root)
        except (OSError, ValueError):
            logger.warning("拒绝清理导出目录外的路径：job_artifact")
            return
        try:
            candidate.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("导出文件删除失败：reason=%s", type(exc).__name__)
            return
        # 同一任务目录可能留有失去租约的旧尝试文件；清理整个 job 目录可避免
        # 已过期任务在共享卷上残留孤儿附件。目录边界已在上方验证。
        if candidate.parent != self.export_root:
            shutil.rmtree(candidate.parent, ignore_errors=True)

    def cleanup_expired(self) -> int:
        now = now_cn_naive()
        with self._begin() as connection:
            self._prepare(connection)
            rows = connection.execute(
                select(_EXPORT_JOBS.c.id, _EXPORT_JOBS.c.artifact_path)
                .where(
                    _EXPORT_JOBS.c.status.in_(_DOWNLOADABLE_STATUSES),
                    _EXPORT_JOBS.c.expires_at.is_not(None),
                    _EXPORT_JOBS.c.expires_at <= now,
                )
                .order_by(_EXPORT_JOBS.c.expires_at, _EXPORT_JOBS.c.id)
                .limit(256)
            ).all()
            has_expired_token = connection.execute(
                select(_EXPORT_DOWNLOAD_TOKENS.c.token_hash)
                .where(_EXPORT_DOWNLOAD_TOKENS.c.expires_at <= now)
                .limit(1)
            ).first() is not None
        if not rows and not has_expired_token:
            # The common list path is read-only.  In particular, do not issue a
            # DELETE that matches zero rows on every /export-jobs poll; SQLite
            # treats that as a write transaction and serializes unrelated reads.
            return 0
        jobs: list[tuple[str, str | None]] = []
        for row in rows:
            job_id = str(row.id)
            current = self.get_job(job_id)
            expires_at = current.get("expires_at") if current is not None else None
            if (
                current is None
                or current.get("status") not in _DOWNLOADABLE_STATUSES
                or not isinstance(expires_at, datetime)
                or expires_at > now
            ):
                # Re-check immediately before deletion.  A partial task may have
                # been manually retried after the initial due-row query; in that
                # case its old artifact must not be deleted by this sweep.
                continue
            jobs.append((job_id, current.get("artifact_path")))
            self._remove_artifact(current.get("artifact_path"))
        if not jobs and not has_expired_token:
            return 0
        with self._begin() as connection:
            self._prepare(connection)
            cleaned = 0
            if jobs:
                result = connection.execute(
                    update(_EXPORT_JOBS)
                    .where(
                        _EXPORT_JOBS.c.id.in_([job_id for job_id, _path in jobs]),
                        _EXPORT_JOBS.c.status.in_(_DOWNLOADABLE_STATUSES),
                        _EXPORT_JOBS.c.expires_at.is_not(None),
                        _EXPORT_JOBS.c.expires_at <= now,
                    )
                    .values(
                        status="expired",
                        progress=100,
                        artifact_path=None,
                        artifact_filename=None,
                        artifact_media_type=None,
                        artifact_bytes=None,
                        updated_at=now,
                    )
                )
                cleaned = int(result.rowcount or 0)
            if has_expired_token:
                connection.execute(
                    delete(_EXPORT_DOWNLOAD_TOKENS).where(
                        _EXPORT_DOWNLOAD_TOKENS.c.expires_at <= now
                    )
                )
            connection.commit()
            return cleaned

    def invalidate_job(
        self,
        job_id: str,
        *,
        claim_token: str | None = None,
        error_message: str = "作业已截止或归档，旧导出包已撤销",
    ) -> bool:
        """Atomically revoke a temporary artifact and remove its file."""

        now = now_cn_naive()
        conditions = [_EXPORT_JOBS.c.id == job_id]
        if claim_token is not None:
            conditions.extend(
                [
                    _EXPORT_JOBS.c.status == "running",
                    _EXPORT_JOBS.c.claim_token == claim_token,
                ]
            )
        with self._begin() as connection:
            self._prepare(connection)
            artifact_path = connection.execute(
                select(_EXPORT_JOBS.c.artifact_path).where(*conditions)
            ).scalar_one_or_none()
            result = connection.execute(
                update(_EXPORT_JOBS)
                .where(*conditions)
                .values(
                    status="expired",
                    progress=100,
                    expires_at=now,
                    artifact_path=None,
                    artifact_filename=None,
                    artifact_media_type=None,
                    artifact_bytes=None,
                    error_code="EXPORT_ARCHIVE_SUPERSEDED",
                    error_message=error_message,
                    updated_at=now,
                )
            )
            connection.commit()
        self._remove_artifact(artifact_path)
        return bool(result.rowcount)

    def authorize_owned_job(self, repository: Repository, job: dict[str, Any]) -> None:
        self._authorize_job(repository, job)

    def _authorize_job(self, repository: Repository, job: dict[str, Any]) -> CurrentUser:
        user = repository.get_user(str(job.get("owner_id") or ""))
        if user is None or not user.password or user.role not in ("admin", "teacher"):
            raise ExportJobError(
                "EXPORT_JOB_FORBIDDEN",
                "当前账号已失效或无权继续使用该导出任务",
                status_code=403,
            )
        current = CurrentUser(
            role=user.role,
            account=user.account,
            user_id=user.id,
            email_verified=bool(user.email_verified),
        )
        try:
            if job.get("scope_type") == "course":
                require_manage_course(repository, current, str(job.get("scope_id") or ""))
            elif job.get("scope_type") == "assignment":
                require_manage_assignment(repository, current, str(job.get("scope_id") or ""))
            else:
                raise ExportJobError(
                    "EXPORT_SCOPE_UNSUPPORTED",
                    "导出范围不受支持",
                    status_code=400,
                )
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            raise ExportJobError(
                str(detail.get("error_code") or "FORBIDDEN"),
                str(detail.get("message") or "当前账号无权继续使用该导出任务"),
                status_code=exc.status_code,
            ) from exc
        return current

    @staticmethod
    def archive_bypasses_job(repository: Repository, job: dict[str, Any]) -> bool:
        """Whether an old attachment export may contain now-archived originals."""

        if job.get("export_type") != "archive":
            return False
        scope_type = job.get("scope_type")
        scope_id = str(job.get("scope_id") or "")
        now = now_cn_naive()
        if scope_type == "assignment":
            assignment = repository.get_assignment(scope_id)
            if assignment is None:
                return True
            return (
                repository.published_archive_for_assignment(scope_id) is not None
                or assignment.deadline <= now
            )
        if scope_type == "course":
            assignments = repository.list_assignments(course_id=scope_id)
            if not assignments and repository.get_course(scope_id) is None:
                return True
            if repository.list_published_archives_for_course(scope_id):
                return True
            # A course artifact built after deadlines remain safe only while all
            # included attachments are still pre-deadline.  Once any deadline
            # passes, revoke it rather than trying to infer its historical byte
            # layout from filenames.
            return any(assignment.deadline <= now for assignment in assignments)
        return True


def _default_export_root(limits: TransferLimits) -> Path:
    configured = os.getenv("EXPORT_JOB_DIR")
    if configured:
        return Path(configured)
    if limits.export_temp_dir:
        return Path(limits.export_temp_dir) / "jobs"
    return Path(tempfile.gettempdir()) / "file-upload-export-jobs"


class _ClaimGuard:
    def __init__(
        self,
        store: ExportJobStore,
        *,
        job_id: str,
        claim_token: str,
        lease_seconds: float,
    ) -> None:
        self.store = store
        self.job_id = job_id
        self.claim_token = claim_token
        self.lease_seconds = lease_seconds
        self.last = 0.0
        self.interval = max(1.0, min(10.0, lease_seconds / 3))

    def checkpoint(self, *, force: bool = False) -> bool:
        now = time.monotonic()
        if not force and now - self.last < self.interval:
            return True
        self.last = now
        return self.store.renew_claim(self.job_id, self.claim_token, self.lease_seconds)


class ExportJobService:
    """创建、自动消费和下载导出任务；不把 ORM 扩展表注入现有模型。"""

    def __init__(
        self,
        engine: Engine,
        storage: StorageService,
        limits: TransferLimits,
        *,
        export_root: str | Path | None = None,
    ) -> None:
        self.engine = engine
        self.storage = storage
        self.limits = limits
        self.store = ExportJobStore(
            engine,
            export_root=export_root or _default_export_root(limits),
        )
        self.lease_seconds = _env_float(
            "EXPORT_JOB_LEASE_SECONDS",
            max(300.0, limits.export_timeout_seconds + 120.0),
            minimum=10.0,
        )

    @classmethod
    def from_repository(
        cls,
        repository: Repository,
        storage: StorageService,
        limits: TransferLimits,
    ) -> "ExportJobService":
        return cls(repository.session.get_bind(), storage, limits)

    def enqueue(
        self,
        repository: Repository,
        current: CurrentUser,
        *,
        scope_type: str,
        scope_id: str,
        export_type: str,
    ) -> dict[str, Any]:
        if export_type not in ("archive", "status"):
            raise ExportJobError("EXPORT_TYPE_UNSUPPORTED", "导出类型不受支持", status_code=400)
        if scope_type == "course":
            course = require_manage_course(repository, current, scope_id)
            scope_name = course.name
        elif scope_type == "assignment":
            assignment = require_manage_assignment(repository, current, scope_id)
            scope_name = assignment.title
            if export_type == "archive" and (
                repository.published_archive_for_assignment(scope_id) is not None
                or assignment.deadline <= now_cn_naive()
            ):
                raise ExportJobError(
                    "EXPORT_ARCHIVE_SUPERSEDED",
                    "作业已截止或归档，旧附件导出入口已关闭，请下载正式归档包",
                    status_code=410,
                )
        else:
            raise ExportJobError("EXPORT_SCOPE_UNSUPPORTED", "导出范围不受支持", status_code=400)
        job = self.store.create_job(
            owner=current,
            scope_type=scope_type,
            scope_id=scope_id,
            scope_name=scope_name,
            export_type=export_type,
        )
        return self.public_job(job)

    def get_job(self, current: CurrentUser, job_id: str) -> dict[str, Any]:
        job = self.store.get_owned_job(job_id, current.user_id)
        if job is None:
            raise ExportJobError("EXPORT_JOB_NOT_FOUND", "导出任务不存在", status_code=404)
        return self.public_job(job)

    def list_jobs(
        self,
        current: CurrentUser,
        *,
        status: str | None,
        page: int,
        page_size: int,
    ) -> dict[str, Any]:
        result = self.store.list_jobs(
            owner_id=current.user_id,
            status=status,
            page=page,
            page_size=page_size,
        )
        # Do not add an expiry scan/token scan to every empty dashboard poll.
        # A downloadable row is the only page state that this route may need to
        # transition to ``expired`` before serialization.  Background workers
        # still perform unconditional cleanup on startup; an explicit service
        # cleanup remains available for maintenance callers.
        now = now_cn_naive()
        has_due_artifact = any(
            job.get("status") in _DOWNLOADABLE_STATUSES
            and isinstance(job.get("expires_at"), datetime)
            and job["expires_at"] <= now
            for job in result["items"]
        )
        if has_due_artifact and self.cleanup_expired():
            result = self.store.list_jobs(
                owner_id=current.user_id,
                status=status,
                page=page,
                page_size=page_size,
            )
        invalidated = False
        for job in result["items"]:
            if (
                job.get("status") in _DOWNLOADABLE_STATUSES
                and self.store.archive_bypasses_job(repository, job)
            ):
                invalidated = self.store.invalidate_job(str(job["id"])) or invalidated
        if invalidated:
            result = self.store.list_jobs(
                owner_id=current.user_id,
                status=status,
                page=page,
                page_size=page_size,
            )
        result["items"] = [self.public_job(job) for job in result["items"]]
        return result

    def cancel(self, current: CurrentUser, job_id: str) -> dict[str, Any]:
        job = self.store.request_cancel(job_id, current.user_id)
        return self.public_job(job)

    def retry(self, current: CurrentUser, job_id: str) -> dict[str, Any]:
        job = self.store.retry_job(job_id, current.user_id)
        return self.public_job(job)

    def download_url(
        self,
        repository: Repository,
        current: CurrentUser,
        job_id: str,
    ) -> dict[str, Any]:
        job = self.store.get_owned_job(job_id, current.user_id)
        if job is None:
            raise ExportJobError("EXPORT_JOB_NOT_FOUND", "导出任务不存在", status_code=404)
        self.store.authorize_owned_job(repository, job)
        if self.store.archive_bypasses_job(repository, job):
            self.store.invalidate_job(str(job["id"]))
            raise ExportJobError(
                "EXPORT_ARCHIVE_SUPERSEDED",
                "作业已截止或归档，旧导出包已撤销，请下载正式归档包",
                status_code=410,
            )
        raw_token, expires_at = self.store.create_download_token(job)
        return {
            "url": f"/api/export-jobs/downloads/{raw_token}",
            "expiresAt": _iso(expires_at),
        }

    def resolve_download(self, repository: Repository, raw_token: str) -> ExportDownload:
        return self.store.resolve_download_token(repository, raw_token)

    def cleanup_expired(self) -> int:
        return self.store.cleanup_expired()

    def public_job(self, job: dict[str, Any]) -> dict[str, Any]:
        result = _json_load(job.get("result_json"), {})
        now = now_cn_naive()
        return {
            "id": job["id"],
            "scopeType": job["scope_type"],
            "scopeId": job["scope_id"],
            "scopeName": job["scope_name"],
            "exportType": job["export_type"],
            "status": job["status"],
            "progress": int(job.get("progress") or 0),
            "filesTotal": int(job.get("files_total") or 0),
            "filesDone": int(job.get("files_done") or 0),
            "missingCount": int(job.get("missing_count") or 0),
            "attempt": int(job.get("attempt") or 0),
            "maxAttempts": int(job.get("max_attempts") or 1),
            "createdAt": _iso(job.get("created_at")),
            "updatedAt": _iso(job.get("updated_at")),
            "startedAt": _iso(job.get("started_at")),
            "finishedAt": _iso(job.get("finished_at")),
            "expiresAt": _iso(job.get("expires_at")),
            "errorCode": job.get("error_code"),
            "errorMessage": job.get("error_message"),
            "cancelRequested": bool(job.get("cancel_requested")),
            "downloadable": self.store._artifact_available(job, now=now),
            "artifact": (
                {
                    "filename": job.get("artifact_filename"),
                    "bytes": int(job.get("artifact_bytes") or 0),
                    "mediaType": job.get("artifact_media_type"),
                }
                if job.get("artifact_filename")
                else None
            ),
            "result": result,
        }

    def process_one(self, worker_id: str) -> dict[str, Any] | None:
        claimed = self.store.claim_next(worker_id=worker_id, lease_seconds=self.lease_seconds)
        if claimed is None:
            return None
        return self._process_claimed(claimed, worker_id=worker_id)

    def _process_claimed(self, job: dict[str, Any], *, worker_id: str) -> dict[str, Any]:
        job_id = str(job["id"])
        claim_token = str(job["claim_token"])
        guard = _ClaimGuard(
            self.store,
            job_id=job_id,
            claim_token=claim_token,
            lease_seconds=self.lease_seconds,
        )
        session: Session | None = None
        artifact: ExportArtifact | None = None
        final_path: str | None = None
        progress_state = {"done": 0, "total": 0}
        try:
            session = create_session_factory(self.engine)()
            repository = Repository(session)
            self.store.authorize_owned_job(repository, job)
            guard.checkpoint(force=True)
            self.store.update_progress(job_id, claim_token, progress=5)

            def progress(completed: int, total: int) -> None:
                progress_state["done"] = max(0, int(completed))
                progress_state["total"] = max(0, int(total))
                if total <= 0:
                    percent = 85
                else:
                    percent = max(6, min(90, 10 + int((completed / total) * 80)))
                if not self.store.update_progress(
                    job_id,
                    claim_token,
                    progress=percent,
                    files_done=completed,
                    files_total=total,
                ):
                    raise ExportBuildCancelled("导出任务已取消或租约已失效")
                guard.checkpoint(force=True)

            export = SubmissionExportService(
                self.limits,
                checkpoint=guard.checkpoint,
                progress_callback=progress,
            )
            artifact = self._build_export(repository, job, export)
            # 下载前使用和生成结束时都重新核对当前角色与资源归属。
            self.store.authorize_owned_job(repository, job)
            if self.store.archive_bypasses_job(repository, job):
                self.store.invalidate_job(job_id, claim_token=claim_token)
                if artifact is not None:
                    _remove_file_quietly(artifact.path)
                    artifact = None
                return self._job_public_or_error(job_id)
            if not os.path.isfile(artifact.path):
                raise ExportJobError(
                    "EXPORT_ARTIFACT_UNAVAILABLE",
                    "导出文件生成失败",
                    status_code=500,
                )
            size = os.path.getsize(artifact.path)
            if size > self.limits.export_max_bytes:
                raise ExportBuildError(ErrorCode.FILE_TOO_LARGE, "导出文件超过临时盘配额")
            missing = _sanitize_missing(artifact.missing)
            final_path = self._persist_artifact(job_id, claim_token, artifact)
            extension = ".csv" if artifact.media_type.startswith("text/csv") else ".zip"
            filename = _safe_download_filename(artifact.filename, extension)
            total_files = progress_state["total"]
            files_done = progress_state["done"]
            if total_files <= 0 and artifact.missing:
                total_files = len(artifact.missing)
                files_done = total_files
            result = {
                "generatedAt": now_cn_naive().isoformat(timespec="seconds"),
                "missingCount": len(missing),
                "missing": missing,
            }
            finished = self.store.finish_succeeded(
                job_id,
                claim_token,
                artifact_path=final_path,
                artifact_filename=filename,
                artifact_media_type=artifact.media_type,
                artifact_bytes=size,
                missing_count=len(missing),
                files_done=files_done,
                files_total=total_files,
                result=result,
            )
            if not finished:
                _remove_file_quietly(final_path)
                final_path = None
            return self._job_public_or_error(job_id)
        except ExportBuildCancelled:
            removed = self.store.finish_cancelled(job_id, claim_token)
            if removed:
                _remove_file_quietly(final_path)
            return self._job_public_or_error(job_id)
        except (ExportBuildError, ExportJobError) as exc:
            if artifact is not None:
                _remove_file_quietly(artifact.path)
            _remove_file_quietly(final_path)
            retryable = (
                isinstance(exc, ExportBuildError)
                and exc.error_code in (ErrorCode.STORAGE_TIMEOUT, ErrorCode.STORAGE_FAILED)
            )
            code = exc.error_code.value if isinstance(exc, ExportBuildError) else exc.code
            message = exc.message
            self.store.finish_failed(
                job_id,
                claim_token,
                error_code=code,
                error_message=message,
                retryable=retryable,
            )
            return self._job_public_or_error(job_id)
        except Exception as exc:
            if artifact is not None:
                _remove_file_quietly(artifact.path)
            _remove_file_quietly(final_path)
            logger.error(
                "导出任务异常：job=%s worker=%s reason=%s",
                job_id,
                worker_id,
                type(exc).__name__,
            )
            self.store.finish_failed(
                job_id,
                claim_token,
                error_code="EXPORT_INTERNAL_ERROR",
                error_message="导出生成失败，系统将按策略重试",
                retryable=True,
            )
            return self._job_public_or_error(job_id)
        finally:
            if session is not None:
                session.close()

    def _build_export(
        self,
        repository: Repository,
        job: dict[str, Any],
        export: SubmissionExportService,
    ) -> ExportArtifact:
        if job["scope_type"] == "course":
            course = repository.get_course(str(job["scope_id"]))
            if course is None:
                raise ExportJobError("COURSE_NOT_FOUND", "课程不存在", status_code=404)
            if job["export_type"] == "status":
                return export.build_course_status(repository, course)
            return export.build_course(repository, self.storage, course)
        assignment = repository.get_assignment(str(job["scope_id"]))
        if assignment is None:
            raise ExportJobError("ASSIGNMENT_NOT_FOUND", "作业不存在", status_code=404)
        course = repository.get_course(assignment.course_id)
        if course is None:
            raise ExportJobError("COURSE_NOT_FOUND", "课程不存在", status_code=404)
        clazz = repository.get_class(course.class_id)
        if job["export_type"] == "status":
            return export.build_assignment_status(repository, assignment, clazz)
        return export.build_assignment(repository, self.storage, assignment, course, clazz)

    def _persist_artifact(
        self,
        job_id: str,
        claim_token: str,
        artifact: ExportArtifact,
    ) -> str:
        directory = self.store.export_root / job_id
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        size = os.path.getsize(artifact.path)
        reserve_bytes = _env_int("EXPORT_JOB_DISK_RESERVE_MB", 256) * 1024 * 1024
        if shutil.disk_usage(self.store.export_root).free < size + reserve_bytes:
            raise ExportBuildError(
                ErrorCode.FILE_TOO_LARGE,
                "服务器临时盘空间不足，导出已取消",
            )
        extension = ".csv" if artifact.media_type.startswith("text/csv") else ".zip"
        # 每次领取使用独立文件名。即使旧 worker 在租约失效后才完成，也不能覆盖或
        # 删除新 worker 已生成的成品。
        destination = directory / f"export-{claim_token[:24]}{extension}"
        if os.path.getsize(artifact.path) > self.limits.export_max_bytes:
            raise ExportBuildError(ErrorCode.FILE_TOO_LARGE, "导出文件超过临时盘配额")
        try:
            os.replace(artifact.path, destination)
        except OSError:
            with open(artifact.path, "rb") as source, open(destination, "wb") as target:
                shutil.copyfileobj(source, target, length=self.limits.export_chunk_size)
                target.flush()
                os.fsync(target.fileno())
            _remove_file_quietly(artifact.path)
        return str(destination)

    def _job_public_or_error(self, job_id: str) -> dict[str, Any]:
        job = self.store.get_job(job_id)
        if job is None:
            raise ExportJobError("EXPORT_JOB_NOT_FOUND", "导出任务不存在", status_code=404)
        return self.public_job(job)


def _remove_file_quietly(path: str | None) -> None:
    if not path:
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        return
    except OSError:
        pass


_INLINE_LOCK = threading.Lock()
_INLINE_EXECUTORS: dict[str, ThreadPoolExecutor] = {}
_INLINE_PENDING: dict[str, int] = {}
_INLINE_CLEANUP_STARTED: set[str] = set()


def run_cleanup_loop(
    service: ExportJobService,
    *,
    stop: threading.Event,
    interval_seconds: float,
) -> None:
    """Run one periodic cleanup coordinator until ``stop`` is set.

    Cleanup is never invoked from ``claim_next`` or list serialization.  The
    store first probes for due rows/tokens and only opens a write transaction
    when work exists, so an idle tick remains read-only.
    """
    interval = max(0.05, float(interval_seconds))
    while not stop.wait(interval):
        try:
            service.cleanup_expired()
        except Exception as exc:  # pragma: no cover - 单次失败不终止后续清理轮次
            logger.error("导出过期清理循环异常：reason=%s", type(exc).__name__)


def _inline_cleanup_interval_seconds() -> float:
    return max(0.05, _env_float("EXPORT_JOB_CLEANUP_INTERVAL_SECONDS", 300.0))


def _run_inline_cleanup_forever(
    engine: Engine,
    storage: StorageService,
    limits: TransferLimits,
) -> None:
    service = ExportJobService(engine, storage, limits)
    # This daemon lives with the Web process.  There is no per-request or
    # per-claim timer: one time-throttled coordinator handles all inline jobs
    # for that Engine until process exit.
    run_cleanup_loop(
        service,
        stop=threading.Event(),
        interval_seconds=_inline_cleanup_interval_seconds(),
    )


def _start_inline_cleanup(
    engine: Engine,
    storage: StorageService,
    limits: TransferLimits,
) -> bool:
    key = f"{id(engine)}:{engine.url}"
    with _INLINE_LOCK:
        if key in _INLINE_CLEANUP_STARTED:
            return False
        _INLINE_CLEANUP_STARTED.add(key)
        thread = threading.Thread(
            target=_run_inline_cleanup_forever,
            args=(engine, storage, limits),
            name="export-inline-cleanup",
            daemon=True,
        )
        thread.start()
        return True


def _run_inline_once(engine: Engine, storage: StorageService, limits: TransferLimits) -> None:
    key = f"{id(engine)}:{engine.url}"
    worker_id = f"inline:{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    service: ExportJobService | None = None
    try:
        service = ExportJobService(engine, storage, limits)
        _start_inline_cleanup(engine, storage, limits)
        while service.process_one(worker_id) is not None:
            pass
    except Exception as exc:
        logger.error("内联导出执行器异常：reason=%s", type(exc).__name__)
    finally:
        with _INLINE_LOCK:
            remaining = _INLINE_PENDING.get(key, 0) - 1
            if remaining > 0:
                _INLINE_PENDING[key] = remaining
            else:
                _INLINE_PENDING.pop(key, None)
        if service is not None and service.store.has_claimable():
            schedule_inline_export_jobs(engine, storage, limits)


def schedule_inline_export_jobs(
    engine: Engine,
    storage: StorageService,
    limits: TransferLimits,
) -> bool:
    """默认单机模式：由 Web 进程内有界线程池消费；独立 worker 可并行接管同一队列。"""
    if os.getenv("EXPORT_JOB_INLINE_WORKER", "true").strip().lower() in {
        "0",
        "false",
        "no",
        "off",
    }:
        return False
    key = f"{id(engine)}:{engine.url}"
    concurrency = _env_int("EXPORT_JOB_INLINE_CONCURRENCY", 1)
    with _INLINE_LOCK:
        pending = _INLINE_PENDING.get(key, 0)
        if pending >= concurrency:
            return False
        executor = _INLINE_EXECUTORS.get(key)
        if executor is None:
            executor = ThreadPoolExecutor(
                max_workers=concurrency,
                thread_name_prefix="export-inline",
            )
            _INLINE_EXECUTORS[key] = executor
        _INLINE_PENDING[key] = pending + 1
        executor.submit(_run_inline_once, engine, storage, limits)
        return True
