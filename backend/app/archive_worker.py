"""作业归档后台 worker：截止扫描、严格打包、清理、提醒与彻底删除。

该模块只编排业务状态，不在导入时访问数据库、MinIO 或 SMTP。打包、存储适配与
ZIP 校验由 :mod:`app.services.archive_package` 提供，API/上传写锁由路由层接入。
所有业务时间使用项目统一的北京时间 naive ``datetime``。

安全边界：

* 只有发布前逐项校验通过的正式对象才会写入 ``archived_at``、``storage_id`` 和
  ``sha256``；只有这些字段完整的 ready 记录才授权删除原件。
* 清理前每次重新校验正式 ZIP；原件大小/摘要不符、共享引用未知、维护租约未知或
  读写租约仍有效时一律保留原件。
* 所有失败只更新状态并保留已发布 ZIP。数据库提交失败不会触发原件删除。
* 管理员删除最终保留 ``status='deleted'`` 墓碑行、快照和删除审计，不会被截止扫描
  重建。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib
import json
import logging
import os
import secrets
import signal
import socket
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from inspect import isawaitable
from typing import Any, Optional

from sqlalchemy import and_, func, inspect, or_, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.adapters.email_service import EmailService
from app.adapters.storage_service import StorageService
from app.config import load_app_env
from app.core.clock import now_cn_naive
from app.db import create_session_factory
from app.models import (
    ArchiveCleanupItem,
    ArchiveDownloadToken,
    ArchiveWorkerState,
    Assignment,
    AssignmentArchive,
    Class,
    Course,
    Submission,
    SubmissionDownloadToken,
    User,
)
from app.repository import Repository
from app.services.assignment_lock import assignment_write_lock
from app.services.maintenance_service import MaintenanceQueue

__all__ = [
    "ArchiveWorkerConfig",
    "ArchiveWorkerScheduler",
    "ArchiveWorkerService",
    "build_archive_filename",
    "format_file_size",
    "notify_inline_worker",
    "run_worker_loop",
    "start_inline_worker",
    "stop_inline_worker",
]

logger = logging.getLogger(__name__)

ARCHIVE_STATUSES = frozenset(
    {"queued", "running", "ready", "failed", "deleting", "deleted"}
)
TEACHER_TTL = timedelta(hours=168)
REMINDER_LEAD = timedelta(hours=24)
_SOURCE_READ_CHUNK = 1024 * 1024


class ArchiveWorkerError(RuntimeError):
    """可安全记录到 ``error_message`` 的归档失败。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ArchiveClaimLost(ArchiveWorkerError):
    def __init__(self) -> None:
        super().__init__("ARCHIVE_CLAIM_LOST", "归档任务租约已失效")


class ArchiveVerificationFailed(ArchiveWorkerError):
    def __init__(self, message: str = "正式归档回读校验失败") -> None:
        super().__init__("ARCHIVE_VERIFY_FAILED", message)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float, *, minimum: float = 1.0) -> float:
    try:
        return max(minimum, float(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


def _json_default(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    raise TypeError(f"not-json-serializable:{type(value).__name__}")


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=_json_default,
    )


def _short_error(exc: BaseException) -> str:
    if isinstance(exc, ArchiveWorkerError):
        return f"{exc.code}: {str(exc)}"[:4000]
    return f"{type(exc).__name__}: {str(exc)}"[:4000]


def _worker_identity(prefix: str = "archive") -> str:
    return f"{prefix}:{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def _safe_size(value: object) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _source_digest(item: Mapping[str, Any]) -> Optional[str]:
    for key in ("sha256", "digest", "sourceSha256", "source_sha256"):
        value = item.get(key)
        if isinstance(value, str):
            digest = value.strip().lower()
            if len(digest) == 64 and all(ch in "0123456789abcdef" for ch in digest):
                return digest
    return None


def format_file_size(size: Optional[int]) -> str:
    """Human-readable size used in the reminder email."""

    value = max(0, int(size or 0))
    units = ("B", "KB", "MB", "GB", "TB")
    rendered = float(value)
    for unit in units:
        if rendered < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(rendered)} B"
            return f"{rendered:.1f} {unit}"
        rendered /= 1024
    return f"{value} B"


def build_archive_filename(
    course_name: str,
    assignment_title: str,
    deadline: datetime,
    assignment_id: str,
) -> str:
    """Build the stable display filename specified by the archive plan."""

    def clean(value: str, limit: int) -> str:
        text = (value or "").strip()
        for char in ("/", "\\", "\0", "\n", "\r", "\t"):
            text = text.replace(char, "_")
        text = text.strip(". ")
        return (text or "未命名")[:limit]

    short_id = (assignment_id or "unknown")[:8]
    return (
        f"{clean(course_name, 50)}_{clean(assignment_title, 60)}_"
        f"{deadline.strftime('%Y%m%d')}_{short_id}.zip"
    )


@dataclass(frozen=True)
class ArchiveWorkerConfig:
    enabled: bool = False
    cleanup_enabled: bool = False
    reminder_enabled: bool = False
    poll_seconds: float = 30.0
    lease_seconds: float = 300.0
    cleanup_lease_seconds: float = 300.0
    reminder_lease_seconds: float = 120.0
    deletion_lease_seconds: float = 300.0
    cleanup_batch_size: int = 50
    reminder_max_attempts: int = 3
    retry_base_seconds: float = 300.0

    @classmethod
    def from_env(cls) -> "ArchiveWorkerConfig":
        return cls(
            enabled=_env_bool("ASSIGNMENT_ARCHIVE_ENABLED", False),
            cleanup_enabled=_env_bool(
                "ASSIGNMENT_ARCHIVE_CLEANUP_ENABLED", False
            ),
            reminder_enabled=_env_bool(
                "ASSIGNMENT_ARCHIVE_REMINDER_ENABLED", False
            ),
            poll_seconds=_env_float("ASSIGNMENT_ARCHIVE_POLL_SECONDS", 30.0),
            lease_seconds=_env_float("ASSIGNMENT_ARCHIVE_LEASE_SECONDS", 300.0),
            cleanup_lease_seconds=_env_float(
                "ASSIGNMENT_ARCHIVE_CLEANUP_LEASE_SECONDS", 300.0
            ),
            reminder_lease_seconds=_env_float(
                "ASSIGNMENT_ARCHIVE_REMINDER_LEASE_SECONDS", 120.0
            ),
            deletion_lease_seconds=_env_float(
                "ASSIGNMENT_ARCHIVE_DELETION_LEASE_SECONDS", 300.0
            ),
            cleanup_batch_size=_env_int(
                "ASSIGNMENT_ARCHIVE_CLEANUP_BATCH_SIZE", 50
            ),
            reminder_max_attempts=_env_int(
                "ASSIGNMENT_ARCHIVE_REMINDER_MAX_ATTEMPTS", 3
            ),
            retry_base_seconds=_env_float(
                "ASSIGNMENT_ARCHIVE_RETRY_BASE_SECONDS", 300.0
            ),
        )

    @property
    def worker_needed(self) -> bool:
        return self.enabled or self.cleanup_enabled or self.reminder_enabled


class _BuildLeaseGuard:
    """Periodically renew the archive/build lease and DB global build lock."""

    def __init__(
        self,
        service: "ArchiveWorkerService",
        archive_id: str,
        claim_token: str,
        worker_id: str,
        lease_seconds: float,
    ) -> None:
        self.service = service
        self.archive_id = archive_id
        self.claim_token = claim_token
        self.worker_id = worker_id
        self.lease_seconds = lease_seconds
        self.interval = max(1.0, min(30.0, lease_seconds / 3))
        self._stop = threading.Event()
        self._lost = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            name=f"archive-lease-{archive_id[:8]}",
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=max(1.0, self.interval + 1.0))

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                if not self.service.renew_build_claim(
                    self.archive_id,
                    self.claim_token,
                    self.worker_id,
                    self.lease_seconds,
                ):
                    self._lost.set()
                    return
            except Exception as exc:
                logger.warning(
                    "归档租约续租异常：archive=%s kind=%s",
                    self.archive_id,
                    type(exc).__name__,
                )
                self._lost.set()
                return

    def ensure_live(self) -> None:
        if self._lost.is_set():
            raise ArchiveClaimLost()


class ArchiveWorkerService:
    """Single-process service object; processes coordinate through DB leases."""

    def __init__(
        self,
        engine: Engine,
        storage: StorageService,
        email: Optional[EmailService] = None,
        *,
        config: Optional[ArchiveWorkerConfig] = None,
        now_provider: Callable[[], datetime] = now_cn_naive,
        snapshot_capture: Optional[Callable[[Repository, str], dict[str, Any]]] = None,
        archive_builder: Optional[
            Callable[
                [StorageService, dict[str, Any], str, Callable[[int], None]],
                dict[str, Any],
            ]
        ] = None,
        archive_verifier: Optional[
            Callable[[StorageService, str, str], bool]
        ] = None,
        maintenance_queue: Optional[MaintenanceQueue] = None,
    ) -> None:
        self.engine = engine
        self.storage = storage
        self.email = email
        self.config = config or ArchiveWorkerConfig.from_env()
        self.now_provider = now_provider
        self._session_factory = create_session_factory(engine)
        self._snapshot_capture = snapshot_capture
        self._archive_builder = archive_builder
        self._archive_verifier = archive_verifier
        self._maintenance_queue = maintenance_queue
        self.worker_id = _worker_identity()

    # ------------------------------------------------------------------ #
    # Package contract / lazy imports                                    #
    # ------------------------------------------------------------------ #

    def _package_functions(
        self,
    ) -> tuple[Callable[..., Any], Callable[..., Any], Callable[..., Any]]:
        if (
            self._snapshot_capture is not None
            and self._archive_builder is not None
            and self._archive_verifier is not None
        ):
            return (
                self._snapshot_capture,
                self._archive_builder,
                self._archive_verifier,
            )
        try:
            module = importlib.import_module("app.services.archive_package")
        except Exception as exc:
            raise ArchiveWorkerError(
                "ARCHIVE_PACKAGE_UNAVAILABLE", "归档打包服务尚未就绪"
            ) from exc
        try:
            return (
                self._snapshot_capture or module.capture_snapshot,
                self._archive_builder or module.build_verified_archive,
                self._archive_verifier or module.verify_stored_archive,
            )
        except AttributeError as exc:
            raise ArchiveWorkerError(
                "ARCHIVE_PACKAGE_CONTRACT", "归档打包服务接口不完整"
            ) from exc

    @staticmethod
    def _validate_snapshot(snapshot: object) -> dict[str, Any]:
        if not isinstance(snapshot, dict):
            raise ArchiveWorkerError("ARCHIVE_SNAPSHOT_INVALID", "归档快照格式无效")
        files = snapshot.get("files")
        if not isinstance(files, list):
            raise ArchiveWorkerError(
                "ARCHIVE_SNAPSHOT_INVALID", "归档快照缺少平铺 files 列表"
            )
        for item in files:
            if not isinstance(item, Mapping):
                raise ArchiveWorkerError(
                    "ARCHIVE_SNAPSHOT_INVALID", "归档附件元数据格式无效"
                )
            if not str(item.get("storageId") or "").strip():
                raise ArchiveWorkerError(
                    "ARCHIVE_SNAPSHOT_INVALID", "归档附件缺少 storageId"
                )
        _canonical_json(snapshot)
        return snapshot

    @staticmethod
    def _validate_build_result(result: object) -> dict[str, Any]:
        if not isinstance(result, dict):
            raise ArchiveWorkerError("ARCHIVE_BUILD_INVALID", "归档构建结果格式无效")
        required = (
            "storage_id",
            "filename",
            "sha256",
            "archive_size",
            "original_size",
            "file_count",
            "manifest",
        )
        missing = [key for key in required if key not in result]
        if missing:
            raise ArchiveWorkerError(
                "ARCHIVE_BUILD_INVALID",
                "归档构建结果缺少字段：" + ",".join(missing),
            )
        storage_id = str(result.get("storage_id") or "").strip()
        digest = str(result.get("sha256") or "").strip().lower()
        if not storage_id:
            raise ArchiveWorkerError("ARCHIVE_BUILD_INVALID", "归档对象键为空")
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise ArchiveWorkerError("ARCHIVE_BUILD_INVALID", "归档 SHA-256 无效")
        for key in ("archive_size", "original_size", "file_count"):
            value = result.get(key)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ArchiveWorkerError(
                    "ARCHIVE_BUILD_INVALID", f"归档字段 {key} 必须为非负整数"
                )
        _canonical_json(result.get("manifest"))
        return result

    # ------------------------------------------------------------------ #
    # Persistence helpers                                                #
    # ------------------------------------------------------------------ #

    def _session(self) -> Session:
        return self._session_factory()

    def ensure_state(self, *, now: Optional[datetime] = None) -> datetime:
        """Persist first auto-archive enable time exactly once."""

        current = now or self.now_provider()
        for _ in range(4):
            session = self._session()
            try:
                state = session.get(ArchiveWorkerState, 1)
                if state is not None:
                    return state.first_enabled_at
                session.add(
                    ArchiveWorkerState(
                        id=1,
                        first_enabled_at=current,
                        created_at=current,
                        updated_at=current,
                    )
                )
                session.commit()
                return current
            except IntegrityError:
                session.rollback()
                continue
            finally:
                session.close()
        session = self._session()
        try:
            state = session.get(ArchiveWorkerState, 1)
            if state is None:
                raise ArchiveWorkerError(
                    "ARCHIVE_STATE_UNAVAILABLE", "无法初始化归档状态"
                )
            return state.first_enabled_at
        finally:
            session.close()

    def _release_builder(self, session: Session, now: datetime) -> None:
        session.execute(
            update(ArchiveWorkerState)
            .where(
                ArchiveWorkerState.id == 1,
                ArchiveWorkerState.builder_owner == self.worker_id,
            )
            .values(
                builder_owner=None,
                builder_lease_expires_at=None,
                updated_at=now,
            )
        )

    # ------------------------------------------------------------------ #
    # Deadline scan and atomic build claim                               #
    # ------------------------------------------------------------------ #

    def scan_due_assignments(self, *, now: Optional[datetime] = None) -> int:
        if not self.config.enabled:
            return 0
        current = now or self.now_provider()
        first_enabled_at = self.ensure_state(now=current)
        session = self._session()
        queued_ids: list[str] = []
        try:
            # A deadline may be extended before packaging starts.  Revoke only
            # queued rows; a running build is handled by its pre-publish checks.
            queued_rows = session.execute(
                select(AssignmentArchive.id, Assignment.deadline)
                .join(Assignment, Assignment.id == AssignmentArchive.assignment_id)
                .where(AssignmentArchive.status == "queued")
            ).all()
            removed = False
            for archive_id, deadline in queued_rows:
                if deadline > current:
                    row = session.get(AssignmentArchive, archive_id)
                    if row is not None:
                        session.delete(row)
                        removed = True
            if removed:
                session.commit()
            else:
                session.rollback()

            existing = set(
                session.scalars(select(AssignmentArchive.assignment_id)).all()
            )
            rows = session.execute(
                select(Assignment, Course, Class, User)
                .join(Course, Assignment.course_id == Course.id)
                .join(Class, Course.class_id == Class.id)
                .join(User, Course.teacher_id == User.id)
                .where(
                    Assignment.deadline <= current,
                    Assignment.deadline >= first_enabled_at,
                )
                .order_by(Assignment.deadline.asc(), Assignment.id.asc())
            ).all()
            queued_ids = [
                assignment.id
                for assignment, *_rest in rows
                if assignment.id not in existing
            ]
        finally:
            session.close()

        inserted = 0
        for assignment_id in queued_ids:
            session = self._session()
            try:
                duplicate = session.scalar(
                    select(AssignmentArchive.id).where(
                        AssignmentArchive.assignment_id == assignment_id
                    )
                )
                if duplicate is not None:
                    continue
                row = session.execute(
                    select(Assignment, Course, Class, User)
                    .join(Course, Assignment.course_id == Course.id)
                    .join(Class, Course.class_id == Class.id)
                    .join(User, Course.teacher_id == User.id)
                    .where(Assignment.id == assignment_id)
                ).first()
                if row is None:
                    continue
                assignment, course, _clazz, teacher = row
                if assignment.deadline > current:
                    continue
                session.add(
                    AssignmentArchive(
                        id=uuid.uuid4().hex,
                        assignment_id=assignment.id,
                        course_id=course.id,
                        teacher_id=course.teacher_id,
                        status="queued",
                        progress=0,
                        assignment_title=assignment.title,
                        course_name=course.name,
                        teacher_name=teacher.name or teacher.account,
                        cleanup_status="pending",
                        created_at=current,
                        updated_at=current,
                    )
                )
                session.commit()
                inserted += 1
            except IntegrityError:
                session.rollback()
            finally:
                session.close()

        session = self._session()
        try:
            state = session.get(ArchiveWorkerState, 1)
            if state is not None:
                state.last_scan_at = current
                state.updated_at = current
                session.commit()
        finally:
            session.close()
        return inserted

    def claim_next_build(
        self, *, now: Optional[datetime] = None
    ) -> Optional[dict[str, Any]]:
        if not self.config.enabled:
            return None
        current = now or self.now_provider()
        lease_until = current + timedelta(seconds=self.config.lease_seconds)
        session = self._session()
        try:
            state_acquired = session.execute(
                update(ArchiveWorkerState)
                .where(
                    ArchiveWorkerState.id == 1,
                    or_(
                        ArchiveWorkerState.builder_lease_expires_at.is_(None),
                        ArchiveWorkerState.builder_lease_expires_at <= current,
                    ),
                )
                .values(
                    builder_owner=self.worker_id,
                    builder_lease_expires_at=lease_until,
                    updated_at=current,
                )
            )
            if int(state_acquired.rowcount or 0) != 1:
                session.rollback()
                return None

            claimable = or_(
                AssignmentArchive.status == "queued",
                and_(
                    AssignmentArchive.status == "running",
                    AssignmentArchive.lease_expires_at.is_not(None),
                    AssignmentArchive.lease_expires_at <= current,
                ),
            )
            candidate = session.execute(
                select(AssignmentArchive)
                .where(
                    claimable,
                    AssignmentArchive.archived_at.is_(None),
                    AssignmentArchive.deleted_at.is_(None),
                )
                .order_by(AssignmentArchive.created_at.asc(), AssignmentArchive.id.asc())
                .limit(1)
            ).scalar_one_or_none()
            if candidate is None:
                self._release_builder(session, current)
                session.commit()
                return None

            claim_token = secrets.token_hex(32)
            attempt_id = uuid.uuid4().hex
            previous_candidate = candidate.candidate_storage_id
            changed = session.execute(
                update(AssignmentArchive)
                .where(AssignmentArchive.id == candidate.id, claimable)
                .values(
                    status="running",
                    progress=0,
                    worker_id=self.worker_id,
                    claim_token=claim_token,
                    lease_expires_at=lease_until,
                    heartbeat_at=current,
                    attempt_count=AssignmentArchive.attempt_count + 1,
                    attempt_id=attempt_id,
                    candidate_storage_id=None,
                    verified_at=None,
                    error_message=None,
                    updated_at=current,
                )
            )
            if int(changed.rowcount or 0) != 1:
                self._release_builder(session, current)
                session.commit()
                return None
            session.commit()
            return {
                "id": candidate.id,
                "assignment_id": candidate.assignment_id,
                "claim_token": claim_token,
                "attempt_id": attempt_id,
                "previous_candidate_storage_id": previous_candidate,
            }
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def renew_build_claim(
        self,
        archive_id: str,
        claim_token: str,
        worker_id: str,
        lease_seconds: float,
    ) -> bool:
        current = self.now_provider()
        lease_until = current + timedelta(seconds=max(5.0, lease_seconds))
        session = self._session()
        try:
            archive_changed = session.execute(
                update(AssignmentArchive)
                .where(
                    AssignmentArchive.id == archive_id,
                    AssignmentArchive.claim_token == claim_token,
                    AssignmentArchive.worker_id == worker_id,
                    AssignmentArchive.status == "running",
                )
                .values(
                    heartbeat_at=current,
                    lease_expires_at=lease_until,
                    updated_at=current,
                )
            )
            state_changed = session.execute(
                update(ArchiveWorkerState)
                .where(
                    ArchiveWorkerState.id == 1,
                    ArchiveWorkerState.builder_owner == worker_id,
                )
                .values(
                    builder_lease_expires_at=lease_until,
                    updated_at=current,
                )
            )
            session.commit()
            return bool(archive_changed.rowcount and state_changed.rowcount)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _update_build_progress(
        self,
        archive_id: str,
        claim_token: str,
        worker_id: str,
        progress: int,
        guard: _BuildLeaseGuard,
    ) -> None:
        guard.ensure_live()
        current = self.now_provider()
        value = max(0, min(99, int(progress)))
        session = self._session()
        try:
            changed = session.execute(
                update(AssignmentArchive)
                .where(
                    AssignmentArchive.id == archive_id,
                    AssignmentArchive.claim_token == claim_token,
                    AssignmentArchive.worker_id == worker_id,
                    AssignmentArchive.status == "running",
                )
                .values(progress=value, updated_at=current)
            )
            session.commit()
            if int(changed.rowcount or 0) != 1:
                raise ArchiveClaimLost()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _persist_snapshot(
        self,
        archive_id: str,
        assignment_id: str,
        claim_token: str,
        snapshot: dict[str, Any],
        *,
        now: datetime,
    ) -> None:
        session = self._session()
        repository = Repository(session)
        snapshot_json = _canonical_json(snapshot)
        snapshot_sha = hashlib.sha256(snapshot_json.encode("utf-8")).hexdigest()
        try:
            with assignment_write_lock(repository, assignment_id) as assignment:
                if assignment.deadline > now:
                    raise ArchiveWorkerError(
                        "ARCHIVE_DEADLINE_EXTENDED", "作业截止时间已延后，撤销归档"
                    )
                archive = session.get(AssignmentArchive, archive_id)
                if (
                    archive is None
                    or archive.claim_token != claim_token
                    or archive.status != "running"
                ):
                    raise ArchiveClaimLost()
                archive.snapshot_json = snapshot_json
                archive.snapshot_sha256 = snapshot_sha
                archive.updated_at = now
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _persist_candidate(
        self,
        archive_id: str,
        claim_token: str,
        storage_id: str,
        *,
        now: datetime,
    ) -> None:
        session = self._session()
        try:
            changed = session.execute(
                update(AssignmentArchive)
                .where(
                    AssignmentArchive.id == archive_id,
                    AssignmentArchive.claim_token == claim_token,
                    AssignmentArchive.status == "running",
                )
                .values(
                    candidate_storage_id=storage_id,
                    progress=90,
                    updated_at=now,
                )
            )
            session.commit()
            if int(changed.rowcount or 0) != 1:
                raise ArchiveClaimLost()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _publish_archive(
        self,
        *,
        archive_id: str,
        assignment_id: str,
        claim_token: str,
        built: dict[str, Any],
        expected_snapshot: dict[str, Any],
        now: datetime,
    ) -> None:
        snapshot_capture, _builder, _verifier = self._package_functions()
        session = self._session()
        repository = Repository(session)
        expected_json = _canonical_json(expected_snapshot)
        try:
            with assignment_write_lock(repository, assignment_id) as assignment:
                archive = session.get(AssignmentArchive, archive_id)
                if (
                    archive is None
                    or archive.claim_token != claim_token
                    or archive.status != "running"
                ):
                    raise ArchiveClaimLost()
                if assignment.deadline > now:
                    raise ArchiveWorkerError(
                        "ARCHIVE_DEADLINE_EXTENDED", "作业截止时间已延后，放弃候选归档"
                    )
                latest_snapshot = self._validate_snapshot(
                    snapshot_capture(repository, assignment_id)
                )
                latest_json = _canonical_json(latest_snapshot)
                if latest_json != expected_json:
                    raise ArchiveWorkerError(
                        "ARCHIVE_SNAPSHOT_CHANGED", "提交快照在打包后发生变化"
                    )

                course = session.get(Course, assignment.course_id)
                teacher = (
                    session.get(User, course.teacher_id)
                    if course is not None
                    else None
                )
                if course is not None:
                    archive.course_id = course.id
                    archive.teacher_id = course.teacher_id
                    archive.course_name = course.name
                archive.assignment_title = assignment.title
                if teacher is not None:
                    archive.teacher_name = teacher.name or teacher.account
                filename = build_archive_filename(
                    archive.course_name,
                    archive.assignment_title,
                    assignment.deadline,
                    assignment.id,
                )
                archive.status = "ready"
                archive.progress = 100
                archive.storage_id = str(built["storage_id"])
                archive.filename = str(built.get("filename") or filename)
                archive.sha256 = str(built["sha256"]).lower()
                archive.archive_size = int(built["archive_size"])
                archive.original_size = int(built["original_size"])
                archive.file_count = int(built["file_count"])
                archive.manifest_json = _canonical_json(built.get("manifest"))
                archive.snapshot_json = latest_json
                archive.snapshot_sha256 = hashlib.sha256(
                    latest_json.encode("utf-8")
                ).hexdigest()
                archive.archived_at = now
                archive.teacher_expires_at = now + TEACHER_TTL
                archive.cleanup_status = "pending"
                archive.cleanup_next_attempt_at = now
                archive.cleanup_error = None
                archive.verified_at = now
                archive.error_message = None
                archive.worker_id = None
                archive.claim_token = None
                archive.lease_expires_at = None
                archive.heartbeat_at = now
                archive.updated_at = now

                manifest_digests, manifest_sizes = self._manifest_sources(
                    built.get("manifest")
                )
                for item in self._unique_cleanup_items(latest_snapshot):
                    storage_id = item["storageId"]
                    session.add(
                        ArchiveCleanupItem(
                            id=uuid.uuid4().hex,
                            archive_id=archive.id,
                            storage_id=storage_id,
                            filename=item.get("name"),
                            expected_size=manifest_sizes.get(
                                storage_id, _safe_size(item.get("size"))
                            ),
                            sha256=_source_digest(item)
                            or manifest_digests.get(storage_id),
                            status="pending",
                            attempts=0,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                archive.cleanup_total = len(
                    {item["storageId"] for item in latest_snapshot["files"]}
                )
                archive.cleanup_done = 0
                archive.cleanup_bytes = 0
                self._release_builder(session, now)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    @staticmethod
    def _unique_cleanup_items(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
        unique: dict[str, dict[str, Any]] = {}
        files = snapshot.get("files")
        if not isinstance(files, list):
            return []
        for raw in files:
            if not isinstance(raw, Mapping):
                continue
            storage_id = str(raw.get("storageId") or "").strip()
            if not storage_id or storage_id in unique:
                continue
            unique[storage_id] = dict(raw)
        return list(unique.values())

    @staticmethod
    def _manifest_sources(
        manifest: object,
    ) -> tuple[dict[str, str], dict[str, int]]:
        """Index verified manifest attachment digests by source storage id."""

        digests: dict[str, str] = {}
        sizes: dict[str, int] = {}
        if not isinstance(manifest, Mapping):
            return digests, sizes
        files = manifest.get("files")
        if not isinstance(files, list):
            return digests, sizes
        for entry in files:
            if not isinstance(entry, Mapping) or entry.get("kind") != "attachment":
                continue
            storage_id = str(entry.get("storageId") or "").strip()
            digest = str(entry.get("sha256") or "").strip().lower()
            size = entry.get("bytes")
            if not storage_id:
                continue
            if len(digest) == 64 and all(
                char in "0123456789abcdef" for char in digest
            ):
                digests[storage_id] = digest
            if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
                sizes[storage_id] = size
        return digests, sizes

    def _finish_build_failed(
        self,
        archive_id: str,
        claim_token: str,
        error: BaseException,
        *,
        now: datetime,
    ) -> bool:
        message = _short_error(error)
        session = self._session()
        try:
            changed = session.execute(
                update(AssignmentArchive)
                .where(
                    AssignmentArchive.id == archive_id,
                    AssignmentArchive.claim_token == claim_token,
                    AssignmentArchive.status == "running",
                )
                .values(
                    status="failed",
                    progress=AssignmentArchive.progress,
                    error_message=message,
                    worker_id=None,
                    claim_token=None,
                    lease_expires_at=None,
                    heartbeat_at=now,
                    updated_at=now,
                )
            )
            self._release_builder(session, now)
            session.commit()
            return int(changed.rowcount or 0) == 1
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _clear_candidate_if_failed(
        self, archive_id: str, storage_id: str
    ) -> None:
        session = self._session()
        try:
            session.execute(
                update(AssignmentArchive)
                .where(
                    AssignmentArchive.id == archive_id,
                    AssignmentArchive.status == "failed",
                    AssignmentArchive.candidate_storage_id == storage_id,
                )
                .values(candidate_storage_id=None)
            )
            session.commit()
        except Exception:
            session.rollback()
        finally:
            session.close()

    def build_next(self, *, now: Optional[datetime] = None) -> Optional[dict[str, Any]]:
        """Claim and process one archive without holding DB I/O during packaging."""

        current = now or self.now_provider()
        claimed = self.claim_next_build(now=current)
        if claimed is None:
            return None
        archive_id = str(claimed["id"])
        claim_token = str(claimed["claim_token"])
        attempt_id = str(claimed["attempt_id"])
        guard = _BuildLeaseGuard(
            self,
            archive_id,
            claim_token,
            self.worker_id,
            self.config.lease_seconds,
        )
        guard.start()
        try:
            old_candidate = claimed.get("previous_candidate_storage_id")
            if old_candidate:
                self._delete_object_best_effort(str(old_candidate))

            session = self._session()
            try:
                repository = Repository(session)
                snapshot_capture, archive_builder, archive_verifier = (
                    self._package_functions()
                )
                snapshot = self._validate_snapshot(
                    snapshot_capture(repository, str(claimed["assignment_id"]))
                )
            finally:
                session.close()
            self._persist_snapshot(
                archive_id,
                str(claimed["assignment_id"]),
                claim_token,
                snapshot,
                now=current,
            )

            def progress(value: int) -> None:
                self._update_build_progress(
                    archive_id, claim_token, self.worker_id, value, guard
                )

            built = self._validate_build_result(
                archive_builder(self.storage, snapshot, attempt_id, progress)
            )
            candidate_storage_id = str(built["storage_id"])
            self._persist_candidate(
                archive_id, claim_token, candidate_storage_id, now=current
            )
            guard.ensure_live()
            verified = archive_verifier(
                self.storage, candidate_storage_id, str(built["sha256"])
            )
            if not verified:
                raise ArchiveVerificationFailed()

            published_at = self.now_provider()
            self._publish_archive(
                archive_id=archive_id,
                assignment_id=str(claimed["assignment_id"]),
                claim_token=claim_token,
                built=built,
                expected_snapshot=snapshot,
                now=published_at,
            )
            return {
                "action": "archive",
                "archiveId": archive_id,
                "status": "ready",
                "archivedAt": published_at,
            }
        except Exception as exc:
            logger.warning(
                "归档任务失败：archive=%s attempt=%s kind=%s",
                archive_id,
                attempt_id,
                type(exc).__name__,
            )
            try:
                failed_marked = self._finish_build_failed(
                    archive_id, claim_token, exc, now=self.now_provider()
                )
                if (
                    failed_marked
                    and candidate_storage_id
                    and self._delete_object_best_effort(candidate_storage_id)
                ):
                    self._clear_candidate_if_failed(
                        archive_id, candidate_storage_id
                    )
            except Exception:
                logger.error("写入归档失败状态异常：archive=%s", archive_id)
            return {
                "action": "archive",
                "archiveId": archive_id,
                "status": "failed",
                "error": _short_error(exc),
            }
        finally:
            guard.stop()

    # ------------------------------------------------------------------ #
    # Safe original-file cleanup                                         #
    # ------------------------------------------------------------------ #

    def _delete_object_best_effort(self, storage_id: str) -> bool:
        try:
            return self.storage.delete(storage_id) is not False
        except Exception as exc:
            logger.warning("候选归档对象清理失败：kind=%s", type(exc).__name__)
            return False

    def _active_maintenance_leases(self, storage_ids: Iterable[str]) -> set[str]:
        ids = set(storage_ids)
        if not ids:
            return set()
        try:
            queue = self._maintenance_queue or MaintenanceQueue()
            return queue.active_leased_ids() & ids
        except Exception as exc:
            logger.warning(
                "归档清理读取维护租约失败：kind=%s", type(exc).__name__
            )
            raise ArchiveWorkerError(
                "ARCHIVE_LEASE_UNKNOWN", "无法确认附件读写租约"
            ) from exc

    def _active_download_token_ids(
        self, storage_ids: Iterable[str], *, now: datetime
    ) -> set[str]:
        ids = set(storage_ids)
        if not ids:
            return set()
        session = self._session()
        try:
            table = SubmissionDownloadToken.__table__
            if not inspect(session.get_bind()).has_table(table.name):
                return set()
            rows = session.execute(
                select(table.c.storage_id).where(
                    table.c.storage_id.in_(ids),
                    table.c.expires_at > now,
                )
            ).scalars()
            return set(rows)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _other_assignment_references(
        self, assignment_id: str, storage_ids: Iterable[str]
    ) -> set[str]:
        requested = set(storage_ids)
        if not requested:
            return set()
        session = self._session()
        try:
            rows = session.scalars(
                select(Submission.files).where(
                    Submission.assignment_id != assignment_id
                )
            ).all()
            found: set[str] = set()
            for files in rows:
                if not isinstance(files, list):
                    continue
                for item in files:
                    if not isinstance(item, Mapping):
                        continue
                    value = str(item.get("storageId") or "")
                    if value in requested:
                        found.add(value)
            return found
        except Exception as exc:
            raise ArchiveWorkerError(
                "ARCHIVE_SHARED_REFERENCE_UNKNOWN", "无法确认附件共享引用"
            ) from exc
        finally:
            session.close()

    def _verify_source_object(self, item: ArchiveCleanupItem) -> tuple[bool, str]:
        stream = None
        try:
            opener = getattr(self.storage, "open_stream", None)
            if not callable(opener):
                return False, "storage-stream-unavailable"
            stream = opener(item.storage_id)
            if stream is None:
                return False, "source-missing"
            digest = hashlib.sha256()
            size = 0
            while True:
                chunk = stream.read(_SOURCE_READ_CHUNK)
                if not chunk:
                    break
                size += len(chunk)
                digest.update(chunk)
            if item.expected_size is not None and size != int(item.expected_size):
                return False, "source-size-mismatch"
            expected_digest = (item.sha256 or "").strip().lower()
            if expected_digest and digest.hexdigest() != expected_digest:
                return False, "source-sha256-mismatch"
            if not expected_digest:
                # New snapshots must carry per-file SHA-256.  Without it the
                # source identity cannot be proven and deletion is not allowed.
                return False, "source-sha256-unavailable"
            return True, ""
        except Exception as exc:
            return False, f"source-read-failed:{type(exc).__name__}"
        finally:
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    def _verify_archive_for_cleanup(self, archive: AssignmentArchive) -> bool:
        if not archive.storage_id or not archive.sha256 or archive.archived_at is None:
            return False
        _snapshot, _builder, verifier = self._package_functions()
        try:
            return bool(verifier(self.storage, archive.storage_id, archive.sha256))
        except Exception as exc:
            raise ArchiveVerificationFailed(
                f"正式归档回读校验异常：{type(exc).__name__}"
            ) from exc

    def _mark_cleanup_item(
        self,
        item_id: str,
        *,
        status: str,
        now: datetime,
        error: Optional[str] = None,
        skip_reason: Optional[str] = None,
        next_attempt_at: Optional[datetime] = None,
    ) -> None:
        session = self._session()
        try:
            item = session.get(ArchiveCleanupItem, item_id)
            if item is None:
                return
            item.status = status
            item.error_message = error
            item.skip_reason = skip_reason
            item.next_attempt_at = next_attempt_at
            item.updated_at = now
            if status in {"completed", "skipped"}:
                item.completed_at = now
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _refresh_cleanup_summary(self, archive_id: str, *, now: datetime) -> str:
        session = self._session()
        try:
            archive = session.get(AssignmentArchive, archive_id)
            if archive is None:
                return "missing"
            items = list(
                session.scalars(
                    select(ArchiveCleanupItem).where(
                        ArchiveCleanupItem.archive_id == archive_id
                    )
                ).all()
            )
            terminal = [
                item for item in items if item.status in {"completed", "skipped"}
            ]
            outstanding = [
                item
                for item in items
                if item.status in {"failed", "running", "pending"}
            ]
            archive.cleanup_total = len(items)
            archive.cleanup_done = len(terminal)
            archive.cleanup_bytes = sum(
                int(item.expected_size or 0)
                for item in items
                if item.status == "completed"
            )
            archive.updated_at = now
            if not outstanding:
                archive.cleanup_status = "completed"
                archive.cleanup_completed_at = now
                archive.cleanup_claim_token = None
                archive.cleanup_worker_id = None
                archive.cleanup_lease_expires_at = None
                archive.cleanup_next_attempt_at = None
                archive.cleanup_error = None
                state = "completed"
            elif any(item.status == "failed" for item in items):
                archive.cleanup_status = "failed"
                archive.cleanup_claim_token = None
                archive.cleanup_worker_id = None
                archive.cleanup_lease_expires_at = None
                archive.cleanup_error = next(
                    (
                        item.error_message
                        for item in items
                        if item.status == "failed" and item.error_message
                    ),
                    "原件清理失败",
                )
                state = "failed"
            else:
                archive.cleanup_status = "pending"
                archive.cleanup_claim_token = None
                archive.cleanup_worker_id = None
                archive.cleanup_lease_expires_at = None
                archive.cleanup_next_attempt_at = now + timedelta(
                    seconds=self.config.retry_base_seconds
                )
                state = "pending"
            session.commit()
            return state
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def claim_cleanup_next(
        self, *, now: Optional[datetime] = None
    ) -> Optional[dict[str, Any]]:
        if not self.config.cleanup_enabled:
            return None
        current = now or self.now_provider()
        lease_until = current + timedelta(seconds=self.config.cleanup_lease_seconds)
        token = secrets.token_hex(32)
        session = self._session()
        try:
            claimable = and_(
                AssignmentArchive.status == "ready",
                AssignmentArchive.archived_at.is_not(None),
                or_(
                    and_(
                        AssignmentArchive.cleanup_status == "pending",
                        or_(
                            AssignmentArchive.cleanup_next_attempt_at.is_(None),
                            AssignmentArchive.cleanup_next_attempt_at <= current,
                        ),
                    ),
                    and_(
                        AssignmentArchive.cleanup_status == "running",
                        AssignmentArchive.cleanup_lease_expires_at.is_not(None),
                        AssignmentArchive.cleanup_lease_expires_at <= current,
                    ),
                ),
            )
            candidate = session.execute(
                select(AssignmentArchive)
                .where(claimable)
                .order_by(
                    AssignmentArchive.archived_at.asc(),
                    AssignmentArchive.id.asc(),
                )
                .limit(1)
            ).scalar_one_or_none()
            if candidate is None:
                session.rollback()
                return None
            changed = session.execute(
                update(AssignmentArchive)
                .where(AssignmentArchive.id == candidate.id, claimable)
                .values(
                    cleanup_status="running",
                    cleanup_worker_id=self.worker_id,
                    cleanup_claim_token=token,
                    cleanup_lease_expires_at=lease_until,
                    cleanup_started_at=func.coalesce(
                        AssignmentArchive.cleanup_started_at, current
                    ),
                    cleanup_next_attempt_at=None,
                    cleanup_error=None,
                    updated_at=current,
                )
            )
            if int(changed.rowcount or 0) != 1:
                session.rollback()
                return None
            session.execute(
                update(ArchiveCleanupItem)
                .where(
                    ArchiveCleanupItem.archive_id == candidate.id,
                    ArchiveCleanupItem.status.in_(("running", "failed")),
                )
                .values(status="pending", updated_at=current)
            )
            session.commit()
            return {
                "id": candidate.id,
                "assignment_id": candidate.assignment_id,
                "claim_token": token,
            }
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _claim_cleanup_item(
        self, archive_id: str, *, now: datetime
    ) -> Optional[ArchiveCleanupItem]:
        session = self._session()
        try:
            item = session.execute(
                select(ArchiveCleanupItem)
                .where(
                    ArchiveCleanupItem.archive_id == archive_id,
                    ArchiveCleanupItem.status == "pending",
                    or_(
                        ArchiveCleanupItem.next_attempt_at.is_(None),
                        ArchiveCleanupItem.next_attempt_at <= now,
                    ),
                )
                .order_by(
                    ArchiveCleanupItem.created_at.asc(),
                    ArchiveCleanupItem.id.asc(),
                )
                .limit(1)
            ).scalar_one_or_none()
            if item is None:
                session.rollback()
                return None
            changed = session.execute(
                update(ArchiveCleanupItem)
                .where(
                    ArchiveCleanupItem.id == item.id,
                    ArchiveCleanupItem.status == "pending",
                )
                .values(
                    status="running",
                    attempts=ArchiveCleanupItem.attempts + 1,
                    updated_at=now,
                )
            )
            session.commit()
            if int(changed.rowcount or 0) != 1:
                return None
            return item
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _pending_cleanup_storage_ids(self, archive_id: str) -> list[str]:
        session = self._session()
        try:
            rows = session.scalars(
                select(ArchiveCleanupItem.storage_id).where(
                    ArchiveCleanupItem.archive_id == archive_id,
                    ArchiveCleanupItem.status.in_(("pending", "running", "failed")),
                )
            ).all()
            return [str(value) for value in rows if value]
        finally:
            session.close()

    def _archive_cleanup_claim_is_live(
        self, archive_id: str, claim_token: str, *, now: datetime
    ) -> Optional[AssignmentArchive]:
        session = self._session()
        try:
            return session.scalar(
                select(AssignmentArchive).where(
                    AssignmentArchive.id == archive_id,
                    AssignmentArchive.cleanup_claim_token == claim_token,
                    AssignmentArchive.cleanup_status == "running",
                    AssignmentArchive.cleanup_lease_expires_at > now,
                )
            )
        finally:
            session.close()

    def process_cleanup_next(
        self, *, now: Optional[datetime] = None
    ) -> Optional[dict[str, Any]]:
        """Clean one archive batch after re-verifying its published ZIP."""

        current = now or self.now_provider()
        claimed = self.claim_cleanup_next(now=current)
        if claimed is None:
            return None
        archive_id = str(claimed["id"])
        claim_token = str(claimed["claim_token"])
        processed = 0
        try:
            archive = self._archive_cleanup_claim_is_live(
                archive_id, claim_token, now=current
            )
            if archive is None:
                return {
                    "action": "cleanup",
                    "archiveId": archive_id,
                    "status": "lost",
                }
            if not self._verify_archive_for_cleanup(archive):
                raise ArchiveVerificationFailed()
            pending_ids = self._pending_cleanup_storage_ids(archive_id)
            shared_references = self._other_assignment_references(
                archive.assignment_id, pending_ids
            )
            maintenance_leases = self._active_maintenance_leases(pending_ids)
            active_downloads = self._active_download_token_ids(
                pending_ids, now=current
            )
            for _ in range(max(1, self.config.cleanup_batch_size)):
                live = self._archive_cleanup_claim_is_live(
                    archive_id, claim_token, now=current
                )
                if live is None:
                    break
                item = self._claim_cleanup_item(archive_id, now=current)
                if item is None:
                    break
                try:
                    if (
                        live.status != "ready"
                        or live.archived_at is None
                        or live.storage_id != archive.storage_id
                        or live.sha256 != archive.sha256
                    ):
                        raise ArchiveVerificationFailed()
                    if item.storage_id in shared_references:
                        self._mark_cleanup_item(
                            item.id,
                            status="skipped",
                            now=current,
                            skip_reason="shared-reference",
                        )
                        processed += 1
                        continue
                    if item.storage_id in maintenance_leases:
                        self._mark_cleanup_item(
                            item.id,
                            status="pending",
                            now=current,
                            next_attempt_at=current
                            + timedelta(seconds=self.config.retry_base_seconds),
                            error="in-flight-lease",
                        )
                        continue
                    if item.storage_id in active_downloads:
                        self._mark_cleanup_item(
                            item.id,
                            status="pending",
                            now=current,
                            next_attempt_at=current + timedelta(seconds=120),
                            error="download-lease-active",
                        )
                        continue
                    verified, reason = self._verify_source_object(item)
                    if not verified:
                        if reason in {
                            "source-missing",
                            "source-sha256-unavailable",
                        }:
                            self._mark_cleanup_item(
                                item.id,
                                status="skipped",
                                now=current,
                                skip_reason=reason,
                            )
                            processed += 1
                            continue
                        self._mark_cleanup_item(
                            item.id,
                            status="failed",
                            now=current,
                            error=reason,
                        )
                        break
                    if self.storage.delete(item.storage_id) is False:
                        raise ArchiveWorkerError(
                            "ARCHIVE_SOURCE_DELETE_FAILED", "原件删除失败"
                        )
                    self._mark_cleanup_item(
                        item.id, status="completed", now=current
                    )
                    processed += 1
                except ArchiveVerificationFailed:
                    self._mark_cleanup_item(
                        item.id,
                        status="failed",
                        now=current,
                        error="archive-verification-failed",
                    )
                    break
                except Exception as exc:
                    self._mark_cleanup_item(
                        item.id,
                        status="pending",
                        now=current,
                        error=_short_error(exc),
                        next_attempt_at=current
                        + timedelta(seconds=self.config.retry_base_seconds),
                    )
                    break
            state = self._refresh_cleanup_summary(
                archive_id, now=self.now_provider()
            )
            return {
                "action": "cleanup",
                "archiveId": archive_id,
                "status": state,
                "processed": processed,
            }
        except Exception as exc:
            logger.warning(
                "归档原件清理异常：archive=%s kind=%s",
                archive_id,
                type(exc).__name__,
            )
            self._fail_cleanup_claim(
                archive_id,
                claim_token,
                _short_error(exc),
                now=self.now_provider(),
            )
            return {
                "action": "cleanup",
                "archiveId": archive_id,
                "status": "failed",
                "error": _short_error(exc),
            }

    def _fail_cleanup_claim(
        self,
        archive_id: str,
        claim_token: str,
        error: str,
        *,
        now: datetime,
    ) -> None:
        session = self._session()
        try:
            session.execute(
                update(AssignmentArchive)
                .where(
                    AssignmentArchive.id == archive_id,
                    AssignmentArchive.cleanup_claim_token == claim_token,
                    AssignmentArchive.status == "ready",
                    AssignmentArchive.cleanup_status == "running",
                )
                .values(
                    cleanup_status="failed",
                    cleanup_error=error,
                    cleanup_worker_id=None,
                    cleanup_claim_token=None,
                    cleanup_lease_expires_at=None,
                    updated_at=now,
                )
            )
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    # ------------------------------------------------------------------ #
    # T+144h reminder with persistent retry/dedup                        #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _reminder_body(archive: AssignmentArchive) -> str:
        expires = archive.teacher_expires_at
        assert expires is not None
        expires_text = expires.strftime("%Y 年 %m 月 %d 日 %H:%M")
        return (
            f"老师您好，您负责的《{archive.course_name}》中的"
            f"“{archive.assignment_title}”归档包（"
            f"{format_file_size(archive.archive_size)}）可下载至北京时间 "
            f"{expires_text}。请在到期前登录作业管理页面下载并妥善保存。到期后您将无法"
            "直接下载，归档文件仍由管理员保管。如需再次获取，请联系管理员。\n\n"
            "[登录作业提交系统](https://ufs.minglog.cn)"
        )

    def _claim_reminder(self, *, now: datetime) -> Optional[dict[str, Any]]:
        if not self.config.reminder_enabled or self.email is None:
            return None
        claim_token = secrets.token_hex(32)
        session = self._session()
        try:
            due_from = now - (TEACHER_TTL - REMINDER_LEAD)
            candidate = session.execute(
                select(AssignmentArchive)
                .where(
                    AssignmentArchive.status == "ready",
                    AssignmentArchive.archived_at.is_not(None),
                    AssignmentArchive.archived_at <= due_from,
                    AssignmentArchive.teacher_expires_at > now,
                    AssignmentArchive.reminder_sent_at.is_(None),
                    AssignmentArchive.reminder_attempts
                    < self.config.reminder_max_attempts,
                    or_(
                        AssignmentArchive.reminder_next_attempt_at.is_(None),
                        AssignmentArchive.reminder_next_attempt_at <= now,
                    ),
                    or_(
                        AssignmentArchive.reminder_lease_expires_at.is_(None),
                        AssignmentArchive.reminder_lease_expires_at <= now,
                    ),
                )
                .order_by(
                    AssignmentArchive.teacher_expires_at.asc(),
                    AssignmentArchive.id.asc(),
                )
                .limit(1)
            ).scalar_one_or_none()
            if candidate is None:
                session.rollback()
                return None
            changed = session.execute(
                update(AssignmentArchive)
                .where(
                    AssignmentArchive.id == candidate.id,
                    AssignmentArchive.reminder_sent_at.is_(None),
                    or_(
                        AssignmentArchive.reminder_lease_expires_at.is_(None),
                        AssignmentArchive.reminder_lease_expires_at <= now,
                    ),
                )
                .values(
                    reminder_claim_token=claim_token,
                    reminder_lease_expires_at=now
                    + timedelta(seconds=self.config.reminder_lease_seconds),
                    updated_at=now,
                )
            )
            if int(changed.rowcount or 0) != 1:
                session.rollback()
                return None
            session.commit()
            return {"id": candidate.id, "claim_token": claim_token}
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _finish_reminder(
        self,
        archive_id: str,
        claim_token: str,
        *,
        success: bool,
        teacher_id: Optional[str],
        error: Optional[str],
        now: datetime,
    ) -> bool:
        session = self._session()
        try:
            archive = session.scalar(
                select(AssignmentArchive).where(
                    AssignmentArchive.id == archive_id,
                    AssignmentArchive.reminder_claim_token == claim_token,
                )
            )
            if archive is None:
                session.rollback()
                return False
            archive.reminder_claim_token = None
            archive.reminder_lease_expires_at = None
            archive.reminder_teacher_id = teacher_id
            archive.updated_at = now
            notify_admin = False
            if success:
                archive.reminder_sent_at = now
                archive.reminder_error = None
                archive.reminder_next_attempt_at = None
            else:
                archive.reminder_attempts += 1
                archive.reminder_error = (error or "邮件发送失败")[:4000]
                if archive.reminder_attempts >= self.config.reminder_max_attempts:
                    archive.reminder_next_attempt_at = None
                    notify_admin = True
                else:
                    wait_seconds = min(
                        3600.0,
                        self.config.retry_base_seconds
                        * (2 ** max(0, archive.reminder_attempts - 1)),
                    )
                    archive.reminder_next_attempt_at = now + timedelta(
                        seconds=wait_seconds
                    )
            session.commit()
            if notify_admin:
                self._notify_archive_admins(
                    archive_id, error or "邮件发送失败", now=now
                )
            return True
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _notify_archive_admins(
        self, archive_id: str, reason: str, *, now: datetime
    ) -> bool:
        if self.email is None:
            return False
        session = self._session()
        try:
            archive = session.get(AssignmentArchive, archive_id)
            if archive is None:
                return False
            if archive.admin_notified_at is not None:
                return True
            admins = list(
                session.scalars(
                    select(User).where(
                        User.role == "admin",
                        User.email.is_not(None),
                        func.trim(User.email) != "",
                    )
                ).all()
            )
            recipients = [str(admin.email).strip() for admin in admins if admin.email]
            if not recipients:
                archive.reminder_error = (reason + "；管理员邮箱缺失")[:4000]
                archive.updated_at = now
                session.commit()
                return False
            archive.admin_notified_at = now
            archive.updated_at = now
            session.commit()
        finally:
            session.close()

        sent = False
        subject = "【作业提交系统】归档下载提醒投递失败"
        body = (
            f"归档记录 {archive_id} 的教师到期提醒投递失败。原因：{reason}。\n"
            "请登录管理员归档列表检查教师邮箱与邮件服务状态。"
        )
        for recipient in recipients:
            try:
                if self._send_email_sync(recipient, subject, body):
                    sent = True
            except Exception:
                logger.warning("归档失败提醒的管理员邮件发送异常")
        return sent

    def _send_email_sync(self, recipient: str, subject: str, body: str) -> bool:
        """Bridge the existing async EmailService into the sync worker thread."""

        if self.email is None:
            return False
        result = self.email.send_message(recipient, subject, body)
        if isawaitable(result):
            result = asyncio.run(result)
        return bool(result)

    def process_reminder_next(
        self, *, now: Optional[datetime] = None
    ) -> Optional[dict[str, Any]]:
        current = now or self.now_provider()
        claimed = self._claim_reminder(now=current)
        if claimed is None:
            return None
        archive_id = str(claimed["id"])
        claim_token = str(claimed["claim_token"])
        session = self._session()
        try:
            archive = session.get(AssignmentArchive, archive_id)
            if archive is None:
                return None
            course = (
                session.get(Course, archive.course_id) if archive is not None else None
            )
            teacher = (
                session.get(User, course.teacher_id) if course is not None else None
            )
            if course is None or teacher is None:
                raise ArchiveWorkerError(
                    "ARCHIVE_TEACHER_MISSING", "当前任课教师不存在"
                )
            if not teacher.email or not teacher.email.strip():
                raise ArchiveWorkerError(
                    "ARCHIVE_TEACHER_EMAIL_MISSING", "教师邮箱缺失"
                )
            subject = (
                f"【作业提交系统】《{archive.course_name}》"
                "作业归档下载权限即将到期"
            )
            body = self._reminder_body(archive)
            recipient = teacher.email.strip()
            teacher_id = teacher.id
        except Exception as exc:
            session.close()
            self._finish_reminder(
                archive_id,
                claim_token,
                success=False,
                teacher_id=None,
                error=_short_error(exc),
                now=self.now_provider(),
            )
            return {
                "action": "reminder",
                "archiveId": archive_id,
                "status": "retrying",
                "error": _short_error(exc),
            }
        finally:
            if session.in_transaction():
                session.rollback()
            session.close()

        success = False
        error: Optional[str] = None
        try:
            success = self._send_email_sync(recipient, subject, body)
            if not success:
                error = "邮件服务返回失败"
        except Exception as exc:
            error = f"{type(exc).__name__}: {str(exc)}"[:4000]
        self._finish_reminder(
            archive_id,
            claim_token,
            success=success,
            teacher_id=teacher_id,
            error=error,
            now=self.now_provider(),
        )
        return {
            "action": "reminder",
            "archiveId": archive_id,
            "status": "sent" if success else "retrying",
        }

    # ------------------------------------------------------------------ #
    # Admin hard delete and tombstone                                    #
    # ------------------------------------------------------------------ #

    def _waiting_download_streams(self, archive_id: str, *, now: datetime) -> int:
        session = self._session()
        try:
            token_table = ArchiveDownloadToken.__table__
            if not inspect(session.get_bind()).has_table(token_table.name):
                return 0
            # Unused links can be invalidated immediately because status=deleting
            # prevents a new issue/redeem.  Only streams that actually started
            # need to finish before either source or archive bytes disappear.
            session.execute(
                token_table.delete().where(
                    token_table.c.archive_id == archive_id,
                    token_table.c.used_at.is_(None),
                )
            )
            count = session.scalar(
                select(func.count())
                .select_from(token_table)
                .where(
                    token_table.c.archive_id == archive_id,
                    token_table.c.used_at.is_not(None),
                    token_table.c.completed_at.is_(None),
                    func.coalesce(
                        token_table.c.lease_expires_at,
                        token_table.c.expires_at,
                    )
                    > now,
                )
            )
            session.commit()
            return int(count or 0)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def claim_deletion_next(
        self, *, now: Optional[datetime] = None
    ) -> Optional[dict[str, Any]]:
        current = now or self.now_provider()
        lease_until = current + timedelta(seconds=self.config.deletion_lease_seconds)
        token = secrets.token_hex(32)
        session = self._session()
        try:
            claimable = and_(
                AssignmentArchive.status == "deleting",
                AssignmentArchive.deleted_by.is_not(None),
                or_(
                    AssignmentArchive.deletion_lease_expires_at.is_(None),
                    AssignmentArchive.deletion_lease_expires_at <= current,
                ),
                or_(
                    AssignmentArchive.deletion_next_attempt_at.is_(None),
                    AssignmentArchive.deletion_next_attempt_at <= current,
                ),
            )
            candidate = session.execute(
                select(AssignmentArchive)
                .where(claimable)
                .order_by(
                    AssignmentArchive.updated_at.asc(),
                    AssignmentArchive.id.asc(),
                )
                .limit(1)
            ).scalar_one_or_none()
            if candidate is None:
                session.rollback()
                return None
            changed = session.execute(
                update(AssignmentArchive)
                .where(AssignmentArchive.id == candidate.id, claimable)
                .values(
                    deletion_worker_id=self.worker_id,
                    deletion_claim_token=token,
                    deletion_lease_expires_at=lease_until,
                    deletion_next_attempt_at=None,
                    deletion_error=None,
                    deletion_attempts=AssignmentArchive.deletion_attempts + 1,
                    updated_at=current,
                )
            )
            if int(changed.rowcount or 0) != 1:
                session.rollback()
                return None
            session.commit()
            return {"id": candidate.id, "claim_token": token}
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _mark_deletion_retry(
        self,
        archive_id: str,
        claim_token: str,
        error: str,
        *,
        now: datetime,
        retry_after: Optional[timedelta] = None,
    ) -> None:
        session = self._session()
        try:
            session.execute(
                update(AssignmentArchive)
                .where(
                    AssignmentArchive.id == archive_id,
                    AssignmentArchive.deletion_claim_token == claim_token,
                    AssignmentArchive.status == "deleting",
                )
                .values(
                    deletion_error=error[:4000],
                    deletion_worker_id=None,
                    deletion_claim_token=None,
                    deletion_lease_expires_at=None,
                    deletion_next_attempt_at=now
                    + (
                        retry_after
                        or timedelta(seconds=self.config.retry_base_seconds)
                    ),
                    updated_at=now,
                )
            )
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _delete_sources_for_admin(
        self,
        archive: AssignmentArchive,
        *,
        now: datetime,
    ) -> tuple[bool, str, int, dict[str, int]]:
        if archive.archived_at is None:
            # A failed build never authorizes source deletion.
            return True, "", 0, {"completed": 0, "skipped": 0, "failed": 0}
        session = self._session()
        try:
            items = list(
                session.scalars(
                    select(ArchiveCleanupItem).where(
                        ArchiveCleanupItem.archive_id == archive.id
                    )
                ).all()
            )
        finally:
            session.close()
        counts = {"completed": 0, "skipped": 0, "failed": 0}
        if archive.file_count and not items:
            return False, "cleanup-items-missing", 0, {
                "completed": 0,
                "skipped": 0,
                "failed": 1,
            }
        deleted = 0
        pending_ids = [
            item.storage_id
            for item in items
            if item.status not in {"completed", "skipped"}
        ]
        try:
            shared_references = self._other_assignment_references(
                archive.assignment_id, pending_ids
            )
            maintenance_leases = self._active_maintenance_leases(pending_ids)
            active_downloads = self._active_download_token_ids(
                pending_ids, now=now
            )
        except Exception as exc:
            return False, _short_error(exc), deleted, counts
        for item in items:
            if item.status == "completed":
                counts["completed"] += 1
                continue
            if item.status == "skipped":
                counts["skipped"] += 1
                continue
            try:
                if item.storage_id in shared_references:
                    self._mark_cleanup_item(
                        item.id,
                        status="skipped",
                        now=now,
                        skip_reason="shared-reference",
                    )
                    counts["skipped"] += 1
                    continue
                if item.storage_id in maintenance_leases:
                    return False, "in-flight-lease", deleted, counts
                if item.storage_id in active_downloads:
                    return False, "download-lease-active", deleted, counts
                verified, reason = self._verify_source_object(item)
                if not verified:
                    if reason in {
                        "source-missing",
                        "source-sha256-unavailable",
                    }:
                        self._mark_cleanup_item(
                            item.id,
                            status="skipped",
                            now=now,
                            skip_reason=reason,
                        )
                        counts["skipped"] += 1
                        continue
                    return False, reason, deleted, counts
                if self.storage.delete(item.storage_id) is False:
                    return False, "source-delete-failed", deleted, counts
                deleted += int(item.expected_size or 0)
                self._mark_cleanup_item(item.id, status="completed", now=now)
                counts["completed"] += 1
            except Exception as exc:
                return False, _short_error(exc), deleted, counts
        return True, "", deleted, counts

    def process_deletion_next(
        self, *, now: Optional[datetime] = None
    ) -> Optional[dict[str, Any]]:
        current = now or self.now_provider()
        claimed = self.claim_deletion_next(now=current)
        if claimed is None:
            return None
        archive_id = str(claimed["id"])
        claim_token = str(claimed["claim_token"])
        deleted_archive_bytes = 0
        try:
            waiting = self._waiting_download_streams(archive_id, now=current)
            if waiting:
                self._mark_deletion_retry(
                    archive_id,
                    claim_token,
                    f"download-stream-active:{waiting}",
                    now=current,
                    retry_after=timedelta(seconds=30),
                )
                return {
                    "action": "delete",
                    "archiveId": archive_id,
                    "status": "waiting-download",
                }

            session = self._session()
            try:
                archive = session.get(AssignmentArchive, archive_id)
                if (
                    archive is None
                    or archive.status != "deleting"
                    or archive.deletion_claim_token != claim_token
                ):
                    return {
                        "action": "delete",
                        "archiveId": archive_id,
                        "status": "lost",
                    }
            finally:
                session.close()

            if archive.archived_at is not None:
                if not self._verify_archive_for_cleanup(archive):
                    raise ArchiveVerificationFailed(
                        "正式归档不可验证，拒绝删除原件"
                    )

            all_sources_done, source_error, deleted_source_bytes, counts = (
                self._delete_sources_for_admin(archive, now=current)
            )
            if not all_sources_done:
                self._mark_deletion_retry(
                    archive_id,
                    claim_token,
                    source_error,
                    now=self.now_provider(),
                )
                return {
                    "action": "delete",
                    "archiveId": archive_id,
                    "status": "retrying",
                    "error": source_error,
                }

            candidate = archive.candidate_storage_id
            final_storage = archive.storage_id
            if candidate and candidate != final_storage:
                if not self._delete_object_best_effort(candidate):
                    raise ArchiveWorkerError(
                        "ARCHIVE_CANDIDATE_DELETE_FAILED", "候选归档对象删除失败"
                    )
                deleted_archive_bytes += int(archive.archive_size or 0)
            if final_storage:
                if self.storage.delete(final_storage) is False:
                    raise ArchiveWorkerError(
                        "ARCHIVE_OBJECT_DELETE_FAILED", "归档对象删除失败"
                    )
                deleted_archive_bytes += int(archive.archive_size or 0)

            finished_at = self.now_provider()
            summary = {
                "deletedAt": finished_at.isoformat(timespec="seconds"),
                "deletedBy": archive.deleted_by,
                "originalBytesDeleted": deleted_source_bytes,
                "archiveBytesDeleted": deleted_archive_bytes,
                "releasedBytes": max(
                    0, deleted_source_bytes - deleted_archive_bytes
                ),
                **counts,
            }
            session = self._session()
            try:
                row = session.get(AssignmentArchive, archive_id)
                if (
                    row is None
                    or row.status != "deleting"
                    or row.deletion_claim_token != claim_token
                ):
                    session.rollback()
                    return {
                        "action": "delete",
                        "archiveId": archive_id,
                        "status": "lost",
                    }
                row.status = "deleted"
                row.deleted_at = finished_at
                row.deletion_worker_id = None
                row.deletion_claim_token = None
                row.deletion_lease_expires_at = None
                row.deletion_next_attempt_at = None
                row.deletion_error = None
                row.candidate_storage_id = None
                row.cleanup_status = "completed"
                row.cleanup_completed_at = finished_at
                row.cleanup_error = None
                row.cleanup_claim_token = None
                row.cleanup_worker_id = None
                row.cleanup_lease_expires_at = None
                row.deleted_bytes = deleted_source_bytes + deleted_archive_bytes
                row.released_bytes = max(
                    0, deleted_source_bytes - deleted_archive_bytes
                )
                row.delete_summary_json = _canonical_json(summary)
                row.updated_at = finished_at
                session.commit()
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()
            return {
                "action": "delete",
                "archiveId": archive_id,
                "status": "deleted",
            }
        except Exception as exc:
            logger.warning(
                "管理员彻底删除归档失败：archive=%s kind=%s",
                archive_id,
                type(exc).__name__,
            )
            self._mark_deletion_retry(
                archive_id,
                claim_token,
                _short_error(exc),
                now=self.now_provider(),
            )
            return {
                "action": "delete",
                "archiveId": archive_id,
                "status": "retrying",
                "error": _short_error(exc),
            }

    # ------------------------------------------------------------------ #
    # Tick / scheduler lifecycle                                         #
    # ------------------------------------------------------------------ #

    def tick(self, *, now: Optional[datetime] = None) -> list[dict[str, Any]]:
        """Run one bounded scheduler turn; each stage fails independently."""

        current = now or self.now_provider()
        results: list[dict[str, Any]] = []
        stages = (
            ("scan", lambda: self._scan_result(current)),
            ("build", lambda: self.build_next(now=current)),
            ("cleanup", lambda: self.process_cleanup_next(now=current)),
            ("reminder", lambda: self.process_reminder_next(now=current)),
            ("deletion", lambda: self.process_deletion_next(now=current)),
        )
        for name, operation in stages:
            try:
                result = operation()
                if result:
                    results.append(result)
            except Exception as exc:
                logger.error(
                    "归档调度阶段异常：stage=%s kind=%s",
                    name,
                    type(exc).__name__,
                )
        return results

    def _scan_result(self, now: datetime) -> Optional[dict[str, Any]]:
        queued = self.scan_due_assignments(now=now)
        return {"action": "scan", "queued": queued} if queued else None


class ArchiveWorkerScheduler:
    """Own one daemon worker thread and a graceful stop event."""

    def __init__(
        self,
        service: ArchiveWorkerService,
        *,
        poll_seconds: float,
        name: str = "assignment-archive-worker",
    ) -> None:
        self.service = service
        self.poll_seconds = max(1.0, float(poll_seconds))
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def start(self) -> "ArchiveWorkerScheduler":
        self._thread.start()
        return self

    def _run(self) -> None:
        if self.service.config.enabled:
            try:
                self.service.ensure_state(now=self.service.now_provider())
            except Exception as exc:
                logger.error(
                    "归档 worker 初始化失败：kind=%s", type(exc).__name__
                )
        while not self._stop.is_set():
            self.service.tick(now=self.service.now_provider())
            if self._wake.wait(self.poll_seconds):
                self._wake.clear()

    def wake(self) -> None:
        """Wake an idle scheduler so a new admin request is not poll-delayed."""

        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread.is_alive():
            self._thread.join(timeout=max(2.0, self.poll_seconds + 1.0))


_inline_lock = threading.Lock()
_inline_scheduler: Optional[ArchiveWorkerScheduler] = None


def start_inline_worker(
    *,
    engine: Optional[Engine] = None,
    storage: Optional[StorageService] = None,
    email: Optional[EmailService] = None,
    config: Optional[ArchiveWorkerConfig] = None,
) -> Optional[ArchiveWorkerScheduler]:
    """Start the lifecycle-owned worker once per process when any switch is on."""

    global _inline_scheduler
    resolved = config or ArchiveWorkerConfig.from_env()
    if not resolved.worker_needed:
        return None
    with _inline_lock:
        if _inline_scheduler is not None and _inline_scheduler._thread.is_alive():
            return _inline_scheduler
        if engine is None or storage is None or email is None:
            from app.api.deps import get_email_service, get_engine, get_storage_service

            engine = engine or get_engine()
            storage = storage or get_storage_service()
            email = email or get_email_service()
        service = ArchiveWorkerService(
            engine,
            storage,
            email,
            config=resolved,
        )
        _inline_scheduler = ArchiveWorkerScheduler(
            service, poll_seconds=resolved.poll_seconds
        ).start()
        return _inline_scheduler


def stop_inline_worker() -> None:
    global _inline_scheduler
    with _inline_lock:
        scheduler = _inline_scheduler
        _inline_scheduler = None
    if scheduler is not None:
        scheduler.stop()


def notify_inline_worker() -> None:
    """Nudge this process's inline scheduler after an admin state change.

    Multi-process deployments still retain the normal database polling
    fallback.  When the request reaches a process that owns an inline worker,
    the delete workflow no longer waits for the next ``poll_seconds`` tick.
    """

    scheduler = _inline_scheduler
    if scheduler is not None and scheduler._thread.is_alive():
        scheduler.wake()


def run_worker_loop(
    service: ArchiveWorkerService,
    *,
    stop: threading.Event,
    once: bool = False,
) -> None:
    if service.config.enabled:
        service.ensure_state(now=service.now_provider())
    while not stop.is_set():
        service.tick(now=service.now_provider())
        if once:
            return
        stop.wait(service.config.poll_seconds)


def main() -> int:
    load_app_env()
    parser = argparse.ArgumentParser(description="作业归档后台 worker")
    parser.add_argument("--once", action="store_true", help="执行一轮后退出")
    parser.add_argument("--poll-seconds", type=float, default=None)
    args = parser.parse_args()
    config = ArchiveWorkerConfig.from_env()
    if args.poll_seconds is not None:
        config = ArchiveWorkerConfig(
            **{**config.__dict__, "poll_seconds": max(1.0, args.poll_seconds)}
        )
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    from app.api.deps import get_email_service, get_engine, get_storage_service

    service = ArchiveWorkerService(
        get_engine(), get_storage_service(), get_email_service(), config=config
    )
    stop = threading.Event()

    def handle_signal(_signum: int, _frame: object) -> None:
        stop.set()

    signal.signal(signal.SIGINT, handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, handle_signal)
    run_worker_loop(service, stop=stop, once=args.once)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
