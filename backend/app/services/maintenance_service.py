"""附件生命周期盘点、持久化清理任务与安全回收。

本模块只操作提交引用和对象存储，不修改业务表结构。清理任务保存在独立的
SQLite 状态库中，首次显式调用或提交补偿失败时才惰性初始化；应用导入、启动
以及普通业务请求都不会触发这张状态库的 DDL。

安全边界
--------

* 只有当前存储适配器按 ``UUID(32 hex)-文件名`` 生成的系统对象才允许由孤立
  盘点回收；其它文件一律只计数、不删除。
* 盘点默认只读。实际删除必须由 CLI 同时给出 ``--execute --confirm-delete``。
* 对象必须超过保留期，且删除前再次执行数据库引用查询、在途租约检查和路径校验。
* 删除失败或崩溃后任务保留在独立状态库中，指数退避重试；超过次数进入
  ``dead_letter``，对象不会被猜测性删除。
* 引用查询失败、对象年龄未知、路径异常、数据库异常均失败关闭，只保留对象。
"""

from __future__ import annotations

import os
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Optional

from sqlalchemy import inspect, select, text
from sqlalchemy.orm import Session

from app.models import Submission

__all__ = [
    "BackupStorageObject",
    "InventoryReport",
    "MaintenanceQueue",
    "MaintenanceRunReport",
    "ReferenceCollection",
    "StorageInventory",
    "collect_references",
    "collect_storage_inventory",
    "default_state_db_path",
    "is_safe_storage_id",
    "is_system_storage_id",
    "record_cleanup_failures",
    "run_inventory",
]

_IGNORED_DIRS = {".archive-staging", ".staging", ".maintenance", "resumable"}
_SYSTEM_BASENAME_RE = re.compile(r"^[0-9a-f]{32}-.+$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return max(minimum, int(raw.strip()))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return max(minimum, float(raw.strip()))
    except (TypeError, ValueError):
        return default


def _iso_utc(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def _timestamp(value: object, *, default: float = 0.0) -> float:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    if hasattr(value, "timestamp"):
        try:
            return float(value.timestamp())  # type: ignore[no-any-return]
        except Exception:
            return default
    return default


def is_safe_storage_id(value: object) -> bool:
    """Return whether a storage id is a safe relative POSIX object name.

    The check rejects absolute paths, backslashes, traversal, empty/repeated
    segments, control characters, and maintenance-internal namespaces.  It is
    intentionally strict on both local disk and MinIO.
    """

    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text or text != value or len(text) > 1024 or _CONTROL_RE.search(text):
        return False
    if text.startswith("/") or "\\" in text:
        return False
    parts = text.split("/")
    if any(not part or part in {".", ".."} for part in parts):
        return False
    if PurePosixPath(text).as_posix() != text:
        return False
    if any(part.lower() in _IGNORED_DIRS for part in parts[:-1]):
        return False
    return True


def is_system_storage_id(value: object) -> bool:
    """Whether an object key follows the adapter-generated ownership pattern."""

    if not is_safe_storage_id(value):
        return False
    assert isinstance(value, str)
    return bool(_SYSTEM_BASENAME_RE.fullmatch(value.rsplit("/", 1)[-1]))


def default_state_db_path() -> Path:
    """Resolve the standalone maintenance job database.

    This path is never the application business database.  Prefer an explicit
    ``MAINTENANCE_STATE_DB`` or a durable ``MAINTENANCE_STATE_DIR`` in
    production.  With neither configured, it falls back under ``UPLOAD_TEMP_DIR``
    (or the OS temp directory), matching the auxiliary upload state location.
    """

    explicit = os.getenv("MAINTENANCE_STATE_DB", "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    state_dir = os.getenv("MAINTENANCE_STATE_DIR", "").strip()
    if state_dir:
        return (Path(state_dir).expanduser() / "maintenance.sqlite3").resolve()
    upload_dir = os.getenv("UPLOAD_TEMP_DIR", "").strip()
    base = Path(upload_dir).expanduser() if upload_dir else Path(tempfile.gettempdir()) / "homework-upload"
    return (base / "maintenance" / "maintenance.sqlite3").resolve()


@dataclass(frozen=True)
class BackupStorageObject:
    """One object discovered in the configured object store."""

    storage_id: str
    size: int
    modified_at: float
    etag: Optional[str] = None
    system_owned: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "storageId": self.storage_id,
            "bytes": self.size,
            "modifiedAt": _iso_utc(self.modified_at),
            "etag": self.etag,
            "systemOwned": self.system_owned,
        }


@dataclass
class StorageInventory:
    backend: str
    objects: dict[str, BackupStorageObject] = field(default_factory=dict)
    ignored_count: int = 0
    errors: list[str] = field(default_factory=list)


@dataclass
class ReferenceCollection:
    """Submission and published archive references read without modifying data."""

    references: dict[str, dict[str, Any]] = field(default_factory=dict)
    required_storage_ids: set[str] = field(default_factory=set)
    archive_storage_ids: set[str] = field(default_factory=set)
    archived_original_storage_ids: set[str] = field(default_factory=set)
    archived_assignment_ids: set[str] = field(default_factory=set)
    reference_count: int = 0
    archive_reference_count: int = 0
    malformed_submission_ids: list[str] = field(default_factory=list)
    malformed_archive_ids: list[str] = field(default_factory=list)

    @property
    def storage_ids(self) -> set[str]:
        """All known keys, including archive packages and archived originals.

        Archived originals may already be gone, but keeping them in this set means a
        generic orphan sweep can never race the archive owner's explicit per-file
        cleanup and delete a still-present original.
        """

        return set(self.references)

    @property
    def safe_to_delete(self) -> bool:
        # A malformed file/archive list means we cannot prove an object is unused.
        return not self.malformed_submission_ids and not self.malformed_archive_ids

    def as_dict(self) -> dict[str, Any]:
        return {
            "referenceCount": self.reference_count,
            "archiveReferenceCount": self.archive_reference_count,
            "uniqueStorageIdCount": len(self.references),
            "requiredStorageIdCount": len(self.required_storage_ids),
            "archivedOriginalCount": len(self.archived_original_storage_ids),
            "archivedAssignmentCount": len(self.archived_assignment_ids),
            "malformedSubmissionCount": len(self.malformed_submission_ids),
            "malformedArchiveCount": len(self.malformed_archive_ids),
            "safeToDelete": self.safe_to_delete,
        }


def _finalize_reference_requirements(result: ReferenceCollection) -> None:
    result.required_storage_ids.clear()
    for storage_id, state in result.references.items():
        assignment_ids = set(state.get("assignmentIds", set()))
        archived_original = (
            storage_id not in result.archive_storage_ids
            and bool(assignment_ids)
            and assignment_ids.issubset(result.archived_assignment_ids)
        )
        if archived_original:
            result.archived_original_storage_ids.add(storage_id)
            state["archivedOriginal"] = True
        else:
            state["archivedOriginal"] = False
        if storage_id in result.archive_storage_ids or not archived_original:
            result.required_storage_ids.add(storage_id)


def _collect_archive_references(
    session: Session,
    result: ReferenceCollection,
) -> None:
    """Merge published archive object references when the extension table exists.

    The archive implementation is an optional explicit migration for older
    databases.  Inventory therefore uses a read-only SQL fallback instead of
    importing the archive model or assuming that the table already exists.
    """

    bind = session.get_bind()
    try:
        inspector = inspect(bind)
        if not inspector.has_table("assignment_archives"):
            _finalize_reference_requirements(result)
            return
        columns = {
            str(column["name"])
            for column in inspector.get_columns("assignment_archives")
        }
    except Exception:
        # A schema-introspection failure makes generic deletion unsafe.
        result.malformed_archive_ids.append("<schema-unavailable>")
        _finalize_reference_requirements(result)
        return

    wanted = (
        "id",
        "assignment_id",
        "storage_id",
        "status",
        "archived_at",
        "deleted_at",
        "cleanup_status",
        "filename",
        "sha256",
        "archive_size",
    )
    selected = [name for name in wanted if name in columns]
    if not {"assignment_id", "storage_id", "archived_at"}.issubset(columns):
        result.malformed_archive_ids.append("<schema-incomplete>")
        _finalize_reference_requirements(result)
        return
    try:
        rows = session.execute(
            text(f"SELECT {', '.join(selected)} FROM assignment_archives")
        ).mappings().all()
    except Exception:
        result.malformed_archive_ids.append("<query-failed>")
        _finalize_reference_requirements(result)
        return

    for raw in rows:
        archive_id = str(raw.get("id") or "<unknown>")
        assignment_id = str(raw.get("assignment_id") or "")
        archived_at = raw.get("archived_at")
        if archived_at is not None and assignment_id:
            result.archived_assignment_ids.add(assignment_id)
        storage_value = raw.get("storage_id")
        if not storage_value:
            continue
        storage_id = str(storage_value)
        if not is_safe_storage_id(storage_id):
            result.malformed_archive_ids.append(archive_id)
            continue
        status = str(raw.get("status") or "")
        deleted = raw.get("deleted_at") is not None or status == "deleted"
        # Do not reserve a package once the administrator has completed hard
        # deletion.  ``deleting`` remains referenced until metadata is finalized.
        if archived_at is None or deleted:
            continue
        state = result.references.setdefault(
            storage_id,
            {
                "storageId": storage_id,
                "names": set(),
                "declaredBytes": set(),
                "declaredSha256": set(),
                "submissionIds": set(),
                "archiveIds": set(),
                "assignmentIds": set(),
                "kind": "archive",
            },
        )
        state["kind"] = "archive"
        state["archiveIds"].add(archive_id)
        state["assignmentIds"].add(assignment_id)
        filename = raw.get("filename")
        if filename:
            state["names"].add(str(filename))
        archive_size = raw.get("archive_size")
        if isinstance(archive_size, int) and archive_size >= 0:
            state["declaredBytes"].add(archive_size)
        digest = raw.get("sha256")
        if isinstance(digest, str) and re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            state["declaredSha256"].add(digest.lower())
        result.archive_storage_ids.add(storage_id)
        result.archive_reference_count += 1

    _finalize_reference_requirements(result)
    # A submission key and an archive key should never collide; if they do, the
    # archive package remains required and the key is not considered cleaned.


def collect_references(session: Session, *, page_size: int = 500) -> ReferenceCollection:
    """Read submission and archive references without modifying business data.

    Rows are streamed in conservative partitions.  Any malformed ``files`` or
    archive row makes generic deletion fail closed for the whole inventory run.
    """

    result = ReferenceCollection()
    stmt = select(Submission.id, Submission.assignment_id, Submission.files).execution_options(
        yield_per=page_size
    )
    for submission_id, assignment_id, files in session.execute(stmt):
        submission_key = str(submission_id)
        assignment_key = str(assignment_id)
        if not isinstance(files, list):
            result.malformed_submission_ids.append(submission_key)
            continue
        for raw in files:
            if not isinstance(raw, Mapping):
                result.malformed_submission_ids.append(submission_key)
                continue
            raw_id = raw.get("storageId")
            if not raw_id:
                result.malformed_submission_ids.append(submission_key)
                continue
            storage_id = str(raw_id)
            if not is_safe_storage_id(storage_id):
                result.malformed_submission_ids.append(submission_key)
                continue
            result.reference_count += 1
            state = result.references.setdefault(
                storage_id,
                {
                    "storageId": storage_id,
                    "names": set(),
                    "declaredBytes": set(),
                    "declaredSha256": set(),
                    "submissionIds": set(),
                    "archiveIds": set(),
                    "assignmentIds": set(),
                    "kind": "attachment",
                },
            )
            state["assignmentIds"].add(assignment_key)
            name = raw.get("name")
            if name:
                state["names"].add(str(name))
            size = raw.get("size")
            if isinstance(size, int) and size >= 0:
                state["declaredBytes"].add(size)
            digest = raw.get("sha256")
            if isinstance(digest, str) and re.fullmatch(r"[0-9a-fA-F]{64}", digest):
                state["declaredSha256"].add(digest.lower())
            state["submissionIds"].add(submission_key)

    _collect_archive_references(session, result)
    return result


def _iter_local_inventory(root: Path) -> StorageInventory:
    inventory = StorageInventory(backend="local")
    root = root.expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError("本地存储目录不存在")

    def visit(directory: Path) -> None:
        try:
            entries = list(os.scandir(directory))
        except OSError as exc:
            inventory.errors.append(type(exc).__name__)
            return
        for entry in entries:
            relative = (Path(entry.path).relative_to(root)).as_posix()
            try:
                if entry.is_symlink():
                    inventory.ignored_count += 1
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name.lower() in _IGNORED_DIRS:
                        inventory.ignored_count += 1
                        continue
                    visit(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    inventory.ignored_count += 1
                    continue
                stat_result = entry.stat(follow_symlinks=False)
            except OSError as exc:
                inventory.errors.append(type(exc).__name__)
                continue
            if not is_safe_storage_id(relative):
                inventory.ignored_count += 1
                continue
            inventory.objects[relative] = BackupStorageObject(
                storage_id=relative,
                size=int(stat_result.st_size),
                modified_at=float(stat_result.st_mtime),
                system_owned=is_system_storage_id(relative),
            )

    visit(root)
    return inventory


def _iter_minio_inventory(storage: Any, now: float) -> StorageInventory:
    inventory = StorageInventory(backend="minio")
    bucket = str(getattr(storage, "bucket", "") or "")
    client_getter = getattr(storage, "_get_client", None)
    if not bucket or not callable(client_getter):
        raise TypeError("MinIO 存储适配器缺少 bucket/_get_client 接口")
    client = client_getter()
    for item in client.list_objects(bucket, recursive=True):
        storage_id = str(getattr(item, "object_name", "") or "")
        if not is_safe_storage_id(storage_id):
            inventory.ignored_count += 1
            continue
        modified = _timestamp(getattr(item, "last_modified", None), default=now)
        inventory.objects[storage_id] = BackupStorageObject(
            storage_id=storage_id,
            size=max(0, int(getattr(item, "size", 0) or 0)),
            modified_at=modified,
            etag=str(getattr(item, "etag", "") or "") or None,
            system_owned=is_system_storage_id(storage_id),
        )
    return inventory


def collect_storage_inventory(storage: Any, *, now: Optional[float] = None) -> StorageInventory:
    """Inventory local disk or MinIO using only the configured system root/bucket."""

    current = time.time() if now is None else float(now)
    base_dir = getattr(storage, "base_dir", None)
    if base_dir:
        return _iter_local_inventory(Path(str(base_dir)))
    if getattr(storage, "bucket", None) and callable(getattr(storage, "_get_client", None)):
        return _iter_minio_inventory(storage, current)
    raise TypeError("不支持的存储适配器：仅支持 LocalDiskStorageService 与 MinioStorageService")


def get_storage_object(
    storage: Any, storage_id: str, *, now: Optional[float] = None
) -> Optional[BackupStorageObject]:
    """Look up one object immediately before deletion without rescanning the root."""

    if not is_safe_storage_id(storage_id):
        return None
    current = time.time() if now is None else float(now)
    base_dir = getattr(storage, "base_dir", None)
    if base_dir:
        root = Path(str(base_dir)).expanduser().resolve()
        candidate = (root / PurePosixPath(storage_id)).resolve()
        try:
            if root != candidate and root not in candidate.parents:
                return None
            stat_result = candidate.stat(follow_symlinks=False)
        except (OSError, ValueError):
            return None
        if not candidate.is_file() or candidate.is_symlink():
            return None
        return BackupStorageObject(
            storage_id=storage_id,
            size=int(stat_result.st_size),
            modified_at=float(stat_result.st_mtime),
            system_owned=is_system_storage_id(storage_id),
        )
    if getattr(storage, "bucket", None) and callable(getattr(storage, "_get_client", None)):
        # Listing a prefix is supported by the MinIO SDK and avoids a full bucket
        # walk.  Exact object names are compared because a prefix can also match
        # sibling keys.
        client = storage._get_client()  # type: ignore[attr-defined]
        for item in client.list_objects(str(storage.bucket), prefix=storage_id, recursive=True):
            if str(getattr(item, "object_name", "")) != storage_id:
                continue
            return BackupStorageObject(
                storage_id=storage_id,
                size=max(0, int(getattr(item, "size", 0) or 0)),
                modified_at=_timestamp(getattr(item, "last_modified", None), default=current),
                etag=str(getattr(item, "etag", "") or "") or None,
                system_owned=is_system_storage_id(storage_id),
            )
        return None
    raise TypeError("不支持的存储适配器")


@dataclass(frozen=True)
class _Job:
    id: str
    storage_id: str
    reason: str
    status: str
    attempts: int
    max_attempts: int
    next_attempt_at: float
    last_error: Optional[str]

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "storageId": self.storage_id,
            "reason": self.reason,
            "status": self.status,
            "attempts": self.attempts,
            "maxAttempts": self.max_attempts,
            "nextAttemptAt": _iso_utc(self.next_attempt_at),
            "lastError": self.last_error,
        }


class MaintenanceQueue:
    """Durable standalone SQLite job queue for attachment deletions."""

    def __init__(
        self,
        state_db_path: str | Path | None = None,
        *,
        max_attempts: Optional[int] = None,
        lease_seconds: Optional[float] = None,
    ) -> None:
        self.path = Path(state_db_path).expanduser().resolve() if state_db_path else default_state_db_path()
        self.max_attempts = max(1, max_attempts or _env_int("MAINTENANCE_TASK_MAX_ATTEMPTS", 8, minimum=1))
        self.lease_seconds = max(30.0, lease_seconds or _env_float("MAINTENANCE_TASK_LEASE_SECONDS", 300.0, minimum=30.0))
        self._schema_lock = threading.Lock()
        self._schema_ready = False

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        connection = sqlite3.connect(str(self.path), timeout=30.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        return connection

    def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        with self._schema_lock:
            if self._schema_ready:
                return
            connection = self._connect()
            try:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA synchronous=FULL")
                connection.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS maintenance_jobs (
                        id TEXT PRIMARY KEY,
                        storage_id TEXT NOT NULL UNIQUE,
                        reason TEXT NOT NULL,
                        status TEXT NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        max_attempts INTEGER NOT NULL,
                        next_attempt_at REAL NOT NULL,
                        last_error TEXT,
                        lease_owner TEXT,
                        lease_until REAL,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        completed_at REAL
                    );
                    CREATE INDEX IF NOT EXISTS ix_maintenance_jobs_due
                        ON maintenance_jobs(status, next_attempt_at);
                    CREATE TABLE IF NOT EXISTS maintenance_leases (
                        storage_id TEXT PRIMARY KEY,
                        owner TEXT NOT NULL,
                        expires_at REAL NOT NULL,
                        created_at REAL NOT NULL
                    );
                    """
                )
                connection.commit()
            finally:
                connection.close()
            self._schema_ready = True

    def enqueue_many(
        self,
        storage_ids: Iterable[str],
        *,
        reason: str,
        now: Optional[float] = None,
        system_only: bool = True,
    ) -> int:
        ids = [
            item
            for item in dict.fromkeys(str(value) for value in storage_ids)
            if (is_system_storage_id(item) if system_only else is_safe_storage_id(item))
        ]
        if not ids:
            return 0
        self.ensure_schema()
        current = time.time() if now is None else float(now)
        safe_reason = re.sub(r"[\x00-\x1f\x7f]", "_", reason)[:160] or "cleanup-retry"
        accepted = len(ids)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            for storage_id in ids:
                existing = connection.execute(
                    "SELECT id, status FROM maintenance_jobs WHERE storage_id=?",
                    (storage_id,),
                ).fetchone()
                if existing is None:
                    connection.execute(
                        """
                        INSERT INTO maintenance_jobs
                            (id, storage_id, reason, status, attempts, max_attempts,
                             next_attempt_at, created_at, updated_at)
                        VALUES (?, ?, ?, 'pending', 0, ?, ?, ?, ?)
                        """,
                        (
                            uuid.uuid4().hex,
                            storage_id,
                            safe_reason,
                            self.max_attempts,
                            current,
                            current,
                            current,
                        ),
                    )
                elif str(existing["status"]) in {"completed", "dead_letter"}:
                    connection.execute(
                        """
                        UPDATE maintenance_jobs
                        SET reason=?, status='pending', attempts=0,
                            next_attempt_at=?, last_error=NULL, lease_owner=NULL,
                            lease_until=NULL, completed_at=NULL, updated_at=?
                        WHERE id=?
                        """,
                        (safe_reason, current, current, existing["id"]),
                    )
                elif str(existing["status"]) in {"pending", "retry"}:
                    connection.execute(
                        """
                        UPDATE maintenance_jobs
                        SET reason=?, next_attempt_at=MIN(next_attempt_at, ?), updated_at=?
                        WHERE id=?
                        """,
                        (safe_reason, current, current, existing["id"]),
                    )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return accepted

    def claim_due(
        self,
        *,
        limit: int = 100,
        now: Optional[float] = None,
        only_storage_ids: Optional[set[str]] = None,
    ) -> list[_Job]:
        self.ensure_schema()
        current = time.time() if now is None else float(now)
        owner = uuid.uuid4().hex
        connection = self._connect()
        claimed: list[_Job] = []
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE maintenance_jobs
                SET status='retry', lease_owner=NULL, lease_until=NULL, updated_at=?
                WHERE status='running' AND lease_until IS NOT NULL AND lease_until < ?
                """,
                (current, current),
            )
            rows = connection.execute(
                """
                SELECT * FROM maintenance_jobs
                WHERE status IN ('pending', 'retry') AND next_attempt_at <= ?
                ORDER BY next_attempt_at, created_at
                LIMIT ?
                """,
                (current, max(1, int(limit)) * 4),
            ).fetchall()
            for row in rows:
                storage_id = str(row["storage_id"])
                if only_storage_ids is not None and storage_id not in only_storage_ids:
                    continue
                updated = connection.execute(
                    """
                    UPDATE maintenance_jobs
                    SET status='running', lease_owner=?, lease_until=?, updated_at=?
                    WHERE id=? AND status IN ('pending', 'retry')
                    """,
                    (owner, current + self.lease_seconds, current, row["id"]),
                )
                if updated.rowcount != 1:
                    continue
                claimed.append(
                    _Job(
                        id=str(row["id"]),
                        storage_id=storage_id,
                        reason=str(row["reason"]),
                        status="running",
                        attempts=int(row["attempts"]),
                        max_attempts=int(row["max_attempts"]),
                        next_attempt_at=float(row["next_attempt_at"]),
                        last_error=row["last_error"],
                    )
                )
                if len(claimed) >= max(1, int(limit)):
                    break
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return claimed

    def complete(self, job_id: str, *, now: Optional[float] = None) -> None:
        self.ensure_schema()
        current = time.time() if now is None else float(now)
        connection = self._connect()
        try:
            connection.execute(
                """
                UPDATE maintenance_jobs
                SET status='completed', completed_at=?, updated_at=?,
                    lease_owner=NULL, lease_until=NULL, last_error=NULL
                WHERE id=?
                """,
                (current, current, job_id),
            )
            connection.commit()
        finally:
            connection.close()

    def retry(
        self,
        job_id: str,
        *,
        error: str,
        now: Optional[float] = None,
        retry_after: Optional[float] = None,
    ) -> bool:
        """Record a sanitized failure and return whether another retry remains."""

        self.ensure_schema()
        current = time.time() if now is None else float(now)
        safe_error = re.sub(r"[\x00-\x1f\x7f]", "_", error)[:300] or "cleanup-failed"
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT attempts, max_attempts FROM maintenance_jobs WHERE id=?",
                (job_id,),
            ).fetchone()
            if row is None:
                connection.rollback()
                return False
            attempts = int(row["attempts"]) + 1
            max_attempts = int(row["max_attempts"])
            if attempts >= max_attempts:
                connection.execute(
                    """
                    UPDATE maintenance_jobs
                    SET status='dead_letter', attempts=?, last_error=?, updated_at=?,
                        lease_owner=NULL, lease_until=NULL
                    WHERE id=?
                    """,
                    (attempts, safe_error, current, job_id),
                )
                remaining = False
            else:
                backoff = retry_after
                if backoff is None:
                    backoff = min(24 * 60 * 60.0, 60.0 * (2 ** max(0, attempts - 1)))
                next_at = current + max(1.0, float(backoff))
                connection.execute(
                    """
                    UPDATE maintenance_jobs
                    SET status='retry', attempts=?, next_attempt_at=?, last_error=?,
                        updated_at=?, lease_owner=NULL, lease_until=NULL
                    WHERE id=?
                    """,
                    (attempts, next_at, safe_error, current, job_id),
                )
                remaining = True
            connection.commit()
            return remaining
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def register_lease(
        self,
        storage_ids: Iterable[str],
        *,
        owner: str,
        ttl_seconds: Optional[float] = None,
        now: Optional[float] = None,
    ) -> int:
        """Protect explicitly in-flight attachment keys from inventory cleanup."""

        ids = [item for item in dict.fromkeys(storage_ids) if is_system_storage_id(item)]
        if not ids:
            return 0
        self.ensure_schema()
        current = time.time() if now is None else float(now)
        expires = current + max(30.0, ttl_seconds or self.lease_seconds)
        safe_owner = re.sub(r"[\x00-\x1f\x7f]", "_", owner)[:160] or "in-flight"
        connection = self._connect()
        try:
            connection.executemany(
                """
                INSERT INTO maintenance_leases(storage_id, owner, expires_at, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(storage_id) DO UPDATE SET
                    owner=excluded.owner,
                    expires_at=MAX(maintenance_leases.expires_at, excluded.expires_at)
                """,
                [(storage_id, safe_owner, expires, current) for storage_id in ids],
            )
            connection.commit()
        finally:
            connection.close()
        return len(ids)

    def release_leases(self, storage_ids: Iterable[str], *, owner: Optional[str] = None) -> int:
        ids = [item for item in dict.fromkeys(storage_ids) if is_safe_storage_id(item)]
        if not ids:
            return 0
        self.ensure_schema()
        connection = self._connect()
        try:
            released = 0
            if owner is None:
                for item in ids:
                    cursor = connection.execute(
                        "DELETE FROM maintenance_leases WHERE storage_id=?", (item,)
                    )
                    released += max(0, cursor.rowcount)
            else:
                for item in ids:
                    cursor = connection.execute(
                        "DELETE FROM maintenance_leases WHERE storage_id=? AND owner=?",
                        (item, owner),
                    )
                    released += max(0, cursor.rowcount)
            connection.commit()
            return released
        finally:
            connection.close()

    def active_leased_ids(self, *, now: Optional[float] = None) -> set[str]:
        self.ensure_schema()
        current = time.time() if now is None else float(now)
        connection = self._connect()
        try:
            connection.execute("DELETE FROM maintenance_leases WHERE expires_at < ?", (current,))
            connection.commit()
            return {
                str(row["storage_id"])
                for row in connection.execute("SELECT storage_id FROM maintenance_leases").fetchall()
            }
        finally:
            connection.close()

    def peek_active_leased_ids(self, *, now: Optional[float] = None) -> set[str]:
        """Read active leases without creating or modifying the state database."""

        if not self.path.is_file():
            return set()
        current = time.time() if now is None else float(now)
        connection = self._connect()
        try:
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_leases'"
            ).fetchone() is None:
                return set()
            return {
                str(row["storage_id"])
                for row in connection.execute(
                    "SELECT storage_id FROM maintenance_leases WHERE expires_at >= ?",
                    (current,),
                ).fetchall()
            }
        finally:
            connection.close()

    def running_job_ids(self) -> set[str]:
        self.ensure_schema()
        connection = self._connect()
        try:
            return {
                str(row["storage_id"])
                for row in connection.execute(
                    "SELECT storage_id FROM maintenance_jobs WHERE status='running'"
                ).fetchall()
            }
        finally:
            connection.close()

    def peek_running_job_ids(self) -> set[str]:
        """Read running jobs without creating the job schema."""

        if not self.path.is_file():
            return set()
        connection = self._connect()
        try:
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_jobs'"
            ).fetchone() is None:
                return set()
            return {
                str(row["storage_id"])
                for row in connection.execute(
                    "SELECT storage_id FROM maintenance_jobs WHERE status='running'"
                ).fetchall()
            }
        finally:
            connection.close()

    def list_jobs(self, *, include_completed: bool = False, limit: int = 500) -> list[dict[str, Any]]:
        self.ensure_schema()
        connection = self._connect()
        try:
            where = "" if include_completed else "WHERE status NOT IN ('completed')"
            rows = connection.execute(
                f"SELECT * FROM maintenance_jobs {where} ORDER BY created_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            jobs = [
                _Job(
                    id=str(row["id"]),
                    storage_id=str(row["storage_id"]),
                    reason=str(row["reason"]),
                    status=str(row["status"]),
                    attempts=int(row["attempts"]),
                    max_attempts=int(row["max_attempts"]),
                    next_attempt_at=float(row["next_attempt_at"]),
                    last_error=row["last_error"],
                )
                for row in rows
            ]
            return [job.as_dict() for job in jobs]
        finally:
            connection.close()

    def summary(self) -> dict[str, int]:
        self.ensure_schema()
        connection = self._connect()
        try:
            result = {str(row["status"]): int(row["count"]) for row in connection.execute(
                "SELECT status, COUNT(*) AS count FROM maintenance_jobs GROUP BY status"
            ).fetchall()}
            result["activeLeases"] = int(
                connection.execute(
                    "SELECT COUNT(*) FROM maintenance_leases WHERE expires_at >= ?",
                    (time.time(),),
                ).fetchone()[0]
            )
            return result
        finally:
            connection.close()

    def peek_summary(self) -> dict[str, int]:
        """Read task counts for dry-run without writing a new state database."""

        if not self.path.is_file():
            return {}
        connection = self._connect()
        try:
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_jobs'"
            ).fetchone() is None:
                return {}
            result = {
                str(row["status"]): int(row["count"])
                for row in connection.execute(
                    "SELECT status, COUNT(*) AS count FROM maintenance_jobs GROUP BY status"
                ).fetchall()
            }
            leases_table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_leases'"
            ).fetchone()
            if leases_table is not None:
                result["activeLeases"] = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM maintenance_leases WHERE expires_at >= ?",
                        (time.time(),),
                    ).fetchone()[0]
                )
            return result
        finally:
            connection.close()


@dataclass
class MaintenanceRunReport:
    dry_run: bool
    backend: str
    retention_seconds: int
    object_count: int = 0
    ignored_count: int = 0
    referenced_count: int = 0
    archive_reference_count: int = 0
    archived_original_count: int = 0
    orphan_count: int = 0
    eligible_count: int = 0
    protected_count: int = 0
    missing_reference_count: int = 0
    claimed: int = 0
    deleted: int = 0
    referenced_kept: int = 0
    retrying: int = 0
    dead_letter: int = 0
    download_tokens_purged: int = 0
    candidates: list[dict[str, Any]] = field(default_factory=list)
    missing_references: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    task_summary: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": "execute" if not self.dry_run else "dry-run",
            "backend": self.backend,
            "retentionSeconds": self.retention_seconds,
            "objectCount": self.object_count,
            "ignoredCount": self.ignored_count,
            "referencedCount": self.referenced_count,
            "archiveReferenceCount": self.archive_reference_count,
            "archivedOriginalCount": self.archived_original_count,
            "orphanCount": self.orphan_count,
            "eligibleCount": self.eligible_count,
            "protectedCount": self.protected_count,
            "missingReferenceCount": self.missing_reference_count,
            "claimed": self.claimed,
            "deleted": self.deleted,
            "referencedKept": self.referenced_kept,
            "retrying": self.retrying,
            "deadLetter": self.dead_letter,
            "downloadTokensPurged": self.download_tokens_purged,
            "candidates": self.candidates,
            "missingReferences": self.missing_references,
            "warnings": self.warnings,
            "taskSummary": self.task_summary,
        }


def _object_age_ready(object_record: BackupStorageObject, current: float, retention: int) -> bool:
    return object_record.modified_at <= current - max(0, retention)


def _run_jobs(
    *,
    session: Session,
    storage: Any,
    queue: MaintenanceQueue,
    now: float,
    retention: int,
    limit: int,
    only_storage_ids: Optional[set[str]] = None,
) -> tuple[int, int, int, int, int]:
    jobs = queue.claim_due(limit=limit, now=now, only_storage_ids=only_storage_ids)
    claimed = len(jobs)
    deleted = referenced_kept = retrying = dead = 0
    if not jobs:
        return claimed, deleted, referenced_kept, retrying, dead

    inventory = collect_storage_inventory(storage, now=now)
    active_leases = queue.active_leased_ids(now=now)
    for job in jobs:
        record = inventory.objects.get(job.storage_id)
        if record is None:
            # Deletion is idempotent: target absence is a completed cleanup.
            queue.complete(job.id, now=now)
            deleted += 1
            continue
        if not record.system_owned or not is_system_storage_id(job.storage_id):
            remaining = queue.retry(
                job.id,
                error="object-key-not-owned",
                now=now,
                retry_after=24 * 60 * 60,
            )
            retrying += 1 if remaining else 0
            dead += 0 if remaining else 1
            continue
        if not _object_age_ready(record, now, retention):
            wait = max(1.0, record.modified_at + retention - now)
            queue.retry(job.id, error="retention-active", now=now, retry_after=wait)
            retrying += 1
            continue
        if job.storage_id in active_leases:
            queue.retry(job.id, error="in-flight-lease", now=now, retry_after=queue.lease_seconds)
            retrying += 1
            continue

        # Submission and published-archive references are re-read immediately
        # before the destructive call.  An archive package is therefore never
        # eligible even if a generic job was queued by an older process.
        try:
            referenced = collect_references(session).references
        except Exception as exc:
            remaining = queue.retry(
                job.id,
                error=f"reference-check-failed:{type(exc).__name__}",
                now=now,
            )
            retrying += 1 if remaining else 0
            dead += 0 if remaining else 1
            continue
        if job.storage_id in referenced:
            queue.complete(job.id, now=now)
            referenced_kept += 1
            continue

        # Reconfirm age after the database check to avoid a clock / inventory race.
        try:
            latest = get_storage_object(storage, job.storage_id, now=now)
            if latest is not None and not _object_age_ready(latest, now, retention):
                wait = max(1.0, latest.modified_at + retention - now)
                queue.retry(job.id, error="retention-active", now=now, retry_after=wait)
                retrying += 1
                continue
        except Exception as exc:
            remaining = queue.retry(
                job.id,
                error=f"final-inventory-failed:{type(exc).__name__}",
                now=now,
            )
            retrying += 1 if remaining else 0
            dead += 0 if remaining else 1
            continue

        try:
            result = storage.delete(job.storage_id)
            if result is False:
                raise OSError("storage-delete-returned-false")
        except Exception as exc:
            remaining = queue.retry(
                job.id,
                error=f"storage-delete-failed:{type(exc).__name__}",
                now=now,
            )
            retrying += 1 if remaining else 0
            dead += 0 if remaining else 1
            continue
        queue.complete(job.id, now=now)
        deleted += 1
    return claimed, deleted, referenced_kept, retrying, dead


def run_inventory(
    *,
    repository: Any,
    storage: Any,
    queue: Optional[MaintenanceQueue] = None,
    retention_seconds: Optional[int] = None,
    execute: bool = False,
    confirm_delete: bool = False,
    now: Optional[float] = None,
    limit: int = 500,
) -> MaintenanceRunReport:
    """Inventory attachments and optionally enqueue/reclaim eligible orphans."""

    current = time.time() if now is None else float(now)
    retention = max(
        0,
        int(
            retention_seconds
            if retention_seconds is not None
            else _env_int("MAINTENANCE_ORPHAN_RETENTION_SECONDS", 24 * 60 * 60)
        ),
    )
    if execute and not confirm_delete:
        raise PermissionError("执行回收必须同时提供 confirm_delete=True")

    task_queue = queue or MaintenanceQueue()
    session: Session = repository.session
    references = collect_references(session)
    inventory = collect_storage_inventory(storage, now=current)
    report = MaintenanceRunReport(
        dry_run=not execute,
        backend=inventory.backend,
        retention_seconds=retention,
        object_count=len(inventory.objects),
        ignored_count=inventory.ignored_count,
        referenced_count=len(references.storage_ids),
        archive_reference_count=len(references.archive_storage_ids),
        archived_original_count=len(references.archived_original_storage_ids),
    )
    report.warnings.extend(inventory.errors)
    if references.malformed_submission_ids:
        report.warnings.append("存在无法解析的提交附件元数据，禁止执行删除")
    if references.malformed_archive_ids:
        report.warnings.append("存在无法解析的归档对象元数据，禁止执行删除")

    referenced_objects = set(references.storage_ids) & set(inventory.objects)
    missing = sorted(references.required_storage_ids - set(inventory.objects))
    report.missing_reference_count = len(missing)
    report.missing_references = [{"storageId": item} for item in missing[: max(1, limit)]]
    if missing:
        report.warnings.append("数据库引用存在缺失对象，只报告不修改")

    if execute:
        active = task_queue.active_leased_ids(now=current) | task_queue.running_job_ids()
    else:
        active = task_queue.peek_active_leased_ids(now=current) | task_queue.peek_running_job_ids()
    orphan_ids = sorted(
        storage_id
        for storage_id, record in inventory.objects.items()
        if record.system_owned and storage_id not in references.storage_ids
    )
    report.orphan_count = len(orphan_ids)
    for storage_id in orphan_ids:
        record = inventory.objects[storage_id]
        if not _object_age_ready(record, current, retention):
            report.protected_count += 1
            continue
        if storage_id in active:
            report.protected_count += 1
            continue
        if not references.safe_to_delete:
            report.protected_count += 1
            continue
        report.eligible_count += 1
        if len(report.candidates) < max(1, limit):
            report.candidates.append(record.as_dict())

    if not execute:
        return report

    eligible_ids = sorted(
        storage_id
        for storage_id in orphan_ids
        if storage_id not in active
        and references.safe_to_delete
        and _object_age_ready(inventory.objects[storage_id], current, retention)
    )
    if eligible_ids:
        task_queue.enqueue_many(eligible_ids, reason="orphan-inventory", now=current)
    claimed, deleted, kept, retrying, dead = _run_jobs(
        session=session,
        storage=storage,
        queue=task_queue,
        now=current,
        retention=retention,
        limit=limit,
    )
    report.claimed = claimed
    report.deleted = deleted
    report.referenced_kept = kept
    report.retrying = retrying
    report.dead_letter = dead
    report.task_summary = task_queue.summary()
    try:
        from app.services.submission_download_service import (
            cleanup_expired_download_tokens,
        )

        report.download_tokens_purged = cleanup_expired_download_tokens(repository)
    except Exception as exc:
        report.warnings.append(
            f"过期附件下载凭据清理失败：{type(exc).__name__}"
        )
    return report


def run_pending_tasks(
    *,
    repository: Any,
    storage: Any,
    queue: Optional[MaintenanceQueue] = None,
    execute: bool = False,
    confirm_delete: bool = False,
    retention_seconds: Optional[int] = None,
    now: Optional[float] = None,
    limit: int = 500,
) -> MaintenanceRunReport:
    """Inspect or run already queued retry tasks only."""

    current = time.time() if now is None else float(now)
    retention = max(
        0,
        int(
            retention_seconds
            if retention_seconds is not None
            else _env_int("MAINTENANCE_ORPHAN_RETENTION_SECONDS", 24 * 60 * 60)
        ),
    )
    if execute and not confirm_delete:
        raise PermissionError("执行清理任务必须同时提供 confirm_delete=True")
    task_queue = queue or MaintenanceQueue()
    inventory = collect_storage_inventory(storage, now=current)
    report = MaintenanceRunReport(
        dry_run=not execute,
        backend=inventory.backend,
        retention_seconds=retention,
        object_count=len(inventory.objects),
        ignored_count=inventory.ignored_count,
    )
    if not execute:
        report.task_summary = task_queue.peek_summary()
        return report
    claimed, deleted, kept, retrying, dead = _run_jobs(
        session=repository.session,
        storage=storage,
        queue=task_queue,
        now=current,
        retention=retention,
        limit=limit,
    )
    report.claimed = claimed
    report.deleted = deleted
    report.referenced_kept = kept
    report.retrying = retrying
    report.dead_letter = dead
    report.task_summary = task_queue.summary()
    try:
        from app.services.submission_download_service import (
            cleanup_expired_download_tokens,
        )

        report.download_tokens_purged = cleanup_expired_download_tokens(repository)
    except Exception as exc:
        report.warnings.append(
            f"过期附件下载凭据清理失败：{type(exc).__name__}"
        )
    return report


def record_cleanup_failures(
    storage_ids: Iterable[str],
    *,
    reason: str,
    state_db_path: str | Path | None = None,
) -> int:
    """Best-effort helper used by submission compensation paths.

    It intentionally queues only adapter-owned object keys.  The caller catches
    queue infrastructure failures so a successful submission response is never
    turned into a failure merely because the auxiliary state store is offline.
    """

    queue = MaintenanceQueue(state_db_path)
    return queue.enqueue_many(storage_ids, reason=reason, system_only=True)
