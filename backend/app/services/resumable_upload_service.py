"""可靠的多文件断点上传暂存与幂等完成服务。

设计约束：

* 不在应用导入或启动阶段创建扩展表；首次调用本服务时才在共享暂存目录内初始化
  独立的 ``resumable_metadata.sqlite3``。现有业务库结构完全不变。
* 分片先写同目录临时文件，校验 SHA-256 与字节数后原子替换；元数据以 SQLite
  ``BEGIN IMMEDIATE`` 事务记录分片状态，重复分片按摘要去重。
* 暂存目录可由多进程共享；完成提交时再使用 POSIX advisory lock 串行化同一
  「学生 + 作业」的最终落库，避免旧上传覆盖更新回执。
* 元数据只保存文件描述、分片摘要和提交回执，不保存文件正文或登录令牌。

服务本身不执行认证与作业范围校验；路由层必须先完成学生角色、邮箱验证状态和
班级归属校验，并在创建与完成时重新核对截止时间。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

try:  # pragma: no cover - Windows 上回退到进程内锁
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

from app.services.transfer_service import TransferLimits

__all__ = [
    "ResumableError",
    "ResumableFileInput",
    "ResumableSession",
    "ResumableUploadService",
    "completion_lock_path",
]

MIB = 1024 * 1024
_DB_NAME = "resumable_metadata.sqlite3"
_SESSIONS_DIR = "sessions"
_LOCKS_DIR = "locks"
_RETENTION_SECONDS = 7 * 24 * 60 * 60
_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS resumable_sequence (
        name TEXT PRIMARY KEY,
        value INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS resumable_sessions (
        id TEXT PRIMARY KEY,
        operation_id TEXT NOT NULL,
        student_id TEXT NOT NULL,
        assignment_id TEXT NOT NULL,
        course_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        fingerprint TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        lease_token TEXT,
        lease_until REAL,
        receipt_json TEXT,
        completed_at REAL,
        notification_claimed INTEGER NOT NULL DEFAULT 0,
        UNIQUE(student_id, operation_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS resumable_files (
        session_id TEXT NOT NULL,
        file_id TEXT NOT NULL,
        position INTEGER NOT NULL,
        client_id TEXT NOT NULL,
        name TEXT NOT NULL,
        size INTEGER NOT NULL,
        last_modified INTEGER NOT NULL,
        content_type TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        chunk_size INTEGER NOT NULL,
        chunk_count INTEGER NOT NULL,
        PRIMARY KEY(session_id, file_id),
        UNIQUE(session_id, position)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS resumable_chunks (
        session_id TEXT NOT NULL,
        file_id TEXT NOT NULL,
        chunk_index INTEGER NOT NULL,
        size INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        status TEXT NOT NULL,
        owner TEXT,
        updated_at REAL NOT NULL,
        PRIMARY KEY(session_id, file_id, chunk_index)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_resumable_sessions_student_assignment
    ON resumable_sessions(student_id, assignment_id, status, version)
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_resumable_sessions_expiry
    ON resumable_sessions(status, expires_at)
    """,
)


class ResumableError(Exception):
    """可稳定映射到 API 错误响应的断点上传异常。"""

    def __init__(
        self,
        status_code: int,
        error_code: str,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message
        self.details = dict(details or {})


@dataclass(frozen=True)
class ResumableFileInput:
    """客户端声明的单个文件；客户端 ID 仅用于本次操作内的文件匹配。"""

    client_id: str
    name: str
    size: int
    last_modified: int
    content_type: str
    sha256: str


@dataclass(frozen=True)
class ResumableSession:
    upload_id: str
    operation_id: str
    student_id: str
    assignment_id: str
    course_id: str
    status: str
    version: int
    fingerprint: str


def _directory_lock_path(root: Path, student_id: str, assignment_id: str) -> Path:
    digest = hashlib.sha256(f"{student_id}\0{assignment_id}".encode("utf-8")).hexdigest()
    return root / _LOCKS_DIR / f"{digest}.lock"


def completion_lock_path(root: str | Path, student_id: str, assignment_id: str) -> Path:
    """返回完成提交使用的跨进程锁文件路径（供测试与运维排查）。"""
    return _directory_lock_path(Path(root), student_id, assignment_id)


def _iso_utc(timestamp: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(timestamp))


def _valid_sha256(value: str) -> bool:
    if len(value) != 64:
        return False
    try:
        int(value, 16)
    except ValueError:
        return False
    return True


def _safe_name(value: str) -> str:
    name = (value or "file").replace("\\", "/").rsplit("/", 1)[-1].strip()
    for bad in ("\x00", "\r", "\n", ":", "*", "?", '"', "<", ">", "|"):
        name = name.replace(bad, "_")
    return name.strip(". ") or "file"


def _extension_allowed(filename: str, allowed: Sequence[str]) -> bool:
    if "*" in allowed:
        return True
    normalized = {
        str(token) if str(token).startswith(".") else f".{token}"
        for token in allowed
        if str(token).strip()
    }
    return Path(filename).suffix.lower() in {token.lower() for token in normalized}


def _fsync_directory(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class ResumableUploadService:
    """共享暂存目录上的断点上传元数据与文件状态机。"""

    def __init__(self, limits: TransferLimits, *, clock: Any = None) -> None:
        self.limits = limits
        root_parent = limits.upload_temp_dir or os.path.join(
            os.getenv("TMPDIR", "/tmp"), "homework-resumable-uploads"
        )
        self.root = Path(root_parent).resolve() / "resumable"
        self.db_path = self.root / _DB_NAME
        self.clock = clock or time.time

    # ------------------------------------------------------------------
    # 惰性初始化和事务
    # ------------------------------------------------------------------

    def _now(self) -> float:
        return float(self.clock())

    def _connect(self) -> sqlite3.Connection:
        self.root.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            self.db_path,
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=30000")
        self._ensure_schema(conn)
        return conn

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        """首次功能使用时创建独立扩展表；不触碰现有业务库。"""
        existing = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'resumable_%'"
            ).fetchall()
        }
        required = {
            "resumable_sequence",
            "resumable_sessions",
            "resumable_files",
            "resumable_chunks",
        }
        if required.issubset(existing):
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            for statement in _SCHEMA:
                conn.execute(statement)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    @contextmanager
    def _transaction(self, conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def _next_version(self, conn: sqlite3.Connection) -> int:
        row = conn.execute(
            "SELECT value FROM resumable_sequence WHERE name='version'"
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO resumable_sequence(name, value) VALUES('version', 1)"
            )
            return 1
        value = int(row[0]) + 1
        conn.execute(
            "UPDATE resumable_sequence SET value=? WHERE name='version'", (value,)
        )
        return value

    def session_directory(self, upload_id: str) -> Path:
        return self.root / _SESSIONS_DIR / upload_id

    def _file_directory(self, upload_id: str, file_id: str) -> Path:
        return self.session_directory(upload_id) / "files" / file_id

    def chunk_path(self, upload_id: str, file_id: str, chunk_index: int) -> Path:
        return self._file_directory(upload_id, file_id) / f"{chunk_index:08d}.chunk"

    def _remove_session_directory(self, upload_id: str) -> None:
        shutil.rmtree(self.session_directory(upload_id), ignore_errors=True)

    # ------------------------------------------------------------------
    # 清理与查询
    # ------------------------------------------------------------------

    def cleanup_expired(self, *, now: float | None = None) -> list[str]:
        """将超时会话标记为 expired 并删除其暂存文件，返回清理 ID。

        所有公开方法都会机会式调用本函数，因此无需应用启动时注册后台任务；部署方
        也可以显式定时执行该清理入口。完成后最早 TTL 到期才删除回执元数据。
        """
        current = self._now() if now is None else float(now)
        conn = self._connect()
        expired: list[str] = []
        old_ids: list[str] = []
        try:
            with self._transaction(conn):
                rows = conn.execute(
                    """
                    SELECT id FROM resumable_sessions
                    WHERE status IN ('open', 'committing') AND expires_at <= ?
                    """,
                    (current,),
                ).fetchall()
                expired = [str(row[0]) for row in rows]
                if expired:
                    placeholders = ",".join("?" for _ in expired)
                    conn.execute(
                        f"""
                        UPDATE resumable_sessions
                        SET status='expired', lease_token=NULL, lease_until=NULL,
                            updated_at=?
                        WHERE id IN ({placeholders})
                        """,
                        (current, *expired),
                    )
                old_rows = conn.execute(
                    """
                    SELECT id FROM resumable_sessions
                    WHERE status IN ('expired', 'cancelled', 'completed')
                      AND updated_at < ?
                    """,
                    (current - _RETENTION_SECONDS,),
                ).fetchall()
                old_ids = [str(row[0]) for row in old_rows]
                if old_ids:
                    placeholders = ",".join("?" for _ in old_ids)
                    conn.execute(
                        f"DELETE FROM resumable_chunks WHERE session_id IN ({placeholders})",
                        old_ids,
                    )
                    conn.execute(
                        f"DELETE FROM resumable_files WHERE session_id IN ({placeholders})",
                        old_ids,
                    )
                    conn.execute(
                        f"DELETE FROM resumable_sessions WHERE id IN ({placeholders})",
                        old_ids,
                    )
        finally:
            conn.close()
        for upload_id in dict.fromkeys([*expired, *old_ids]):
            self._remove_session_directory(upload_id)
        return expired

    def _load_session_row(
        self, conn: sqlite3.Connection, upload_id: str, student_id: str
    ) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM resumable_sessions WHERE id=? AND student_id=?",
            (upload_id, student_id),
        ).fetchone()
        if row is None:
            raise ResumableError(404, "RESUME_UPLOAD_NOT_FOUND", "断点上传不存在")
        if row["status"] in {"expired", "cancelled"}:
            raise ResumableError(
                410,
                "RESUME_UPLOAD_EXPIRED" if row["status"] == "expired" else "RESUME_UPLOAD_CANCELLED",
                "断点上传已过期，请重新选择文件开始" if row["status"] == "expired" else "断点上传已取消",
            )
        if row["status"] == "stale":
            raise ResumableError(
                409,
                "STALE_UPLOAD",
                "该上传已被更新版本替代，旧暂存不会覆盖新回执",
            )
        return row

    def _file_rows(
        self, conn: sqlite3.Connection, upload_id: str
    ) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM resumable_files WHERE session_id=? ORDER BY position",
            (upload_id,),
        ).fetchall()

    def _chunk_rows(
        self, conn: sqlite3.Connection, upload_id: str, file_id: str | None = None
    ) -> list[sqlite3.Row]:
        if file_id is None:
            return conn.execute(
                "SELECT * FROM resumable_chunks WHERE session_id=? ORDER BY file_id, chunk_index",
                (upload_id,),
            ).fetchall()
        return conn.execute(
            "SELECT * FROM resumable_chunks WHERE session_id=? AND file_id=? ORDER BY chunk_index",
            (upload_id, file_id),
        ).fetchall()

    def _serialize_session(
        self, conn: sqlite3.Connection, row: sqlite3.Row
    ) -> dict[str, Any]:
        files = self._file_rows(conn, str(row["id"]))
        chunks = self._chunk_rows(conn, str(row["id"]))
        by_file: dict[str, list[sqlite3.Row]] = {}
        for chunk in chunks:
            by_file.setdefault(str(chunk["file_id"]), []).append(chunk)
        file_payloads: list[dict[str, Any]] = []
        uploaded_total = 0
        for file_row in files:
            file_chunks = by_file.get(str(file_row["file_id"]), [])
            ready_chunks = [
                chunk for chunk in file_chunks if str(chunk["status"]) == "ready"
            ]
            uploaded_indexes = [int(chunk["chunk_index"]) for chunk in ready_chunks]
            uploaded_bytes = sum(int(chunk["size"]) for chunk in ready_chunks)
            uploaded_total += uploaded_bytes
            expected_indexes = list(range(int(file_row["chunk_count"])))
            missing = [index for index in expected_indexes if index not in uploaded_indexes]
            file_payloads.append(
                {
                    "fileId": str(file_row["file_id"]),
                    "clientId": str(file_row["client_id"]),
                    "position": int(file_row["position"]),
                    "name": str(file_row["name"]),
                    "size": int(file_row["size"]),
                    "lastModified": int(file_row["last_modified"]),
                    "type": str(file_row["content_type"]),
                    "sha256": str(file_row["sha256"]),
                    "chunkSize": int(file_row["chunk_size"]),
                    "chunkCount": int(file_row["chunk_count"]),
                    "uploadedChunks": sorted(uploaded_indexes),
                    "missingChunks": missing,
                    "uploadedBytes": uploaded_bytes,
                    "complete": not missing,
                }
            )
        receipt = None
        if row["receipt_json"]:
            try:
                receipt = json.loads(str(row["receipt_json"]))
            except (TypeError, ValueError):
                receipt = None
        return {
            "uploadId": str(row["id"]),
            "operationId": str(row["operation_id"]),
            "assignmentId": str(row["assignment_id"]),
            "status": str(row["status"]),
            "createdAt": _iso_utc(float(row["created_at"])),
            "updatedAt": _iso_utc(float(row["updated_at"])),
            "expiresAt": _iso_utc(float(row["expires_at"])),
            "serverNow": _iso_utc(self._now()),
            "limits": {
                "chunkSize": int(files[0]["chunk_size"]) if files else self.limits.resumable_chunk_bytes,
                "maxChunks": self.limits.resumable_max_chunks,
                "ttlSeconds": self.limits.resumable_ttl_seconds,
            },
            "files": file_payloads,
            "uploadedBytes": uploaded_total,
            "totalBytes": sum(int(item["size"]) for item in file_payloads),
            "receipt": receipt,
        }

    # ------------------------------------------------------------------
    # 创建
    # ------------------------------------------------------------------

    def create(
        self,
        *,
        assignment_id: str,
        course_id: str,
        student_id: str,
        operation_id: str,
        files: Sequence[ResumableFileInput],
        allowed_extensions: Sequence[str],
        max_file_bytes: int,
        total_limit_bytes: int,
    ) -> dict[str, Any]:
        operation_id = operation_id.strip()
        if not operation_id or len(operation_id) > 128:
            raise ResumableError(400, "INVALID_OPERATION_ID", "幂等操作 ID 长度必须为 1-128")
        if not files:
            raise ResumableError(400, "EMPTY_FILE", "请至少选择一个文件")
        if len(files) > self.limits.max_files:
            raise ResumableError(
                400,
                "BATCH_LIMIT_EXCEEDED",
                f"一次最多提交 {self.limits.max_files} 个文件",
                details={"limit": self.limits.max_files},
            )

        canonical: list[dict[str, Any]] = []
        total_bytes = 0
        total_chunks = 0
        for position, item in enumerate(files):
            name = _safe_name(item.name)
            if not _extension_allowed(name, allowed_extensions):
                raise ResumableError(
                    400,
                    "EXTENSION_NOT_ALLOWED",
                    "文件扩展名不被允许",
                    details={"fileName": name, "allowed": list(allowed_extensions)},
                )
            if item.size <= 0:
                raise ResumableError(
                    400, "EMPTY_FILE", "文件为空", details={"fileName": name}
                )
            if item.size > max_file_bytes:
                raise ResumableError(
                    413,
                    "FILE_TOO_LARGE",
                    "文件超过单件大小限制",
                    details={"fileName": name, "limit": max_file_bytes},
                )
            total_bytes += item.size
            if total_bytes > total_limit_bytes:
                raise ResumableError(
                    413,
                    "FILE_TOO_LARGE",
                    "本次提交总大小超过限制",
                    details={"limit": total_limit_bytes, "kind": "total_size"},
                )
            sha = item.sha256.strip().lower()
            if not _valid_sha256(sha):
                raise ResumableError(
                    422,
                    "INVALID_FILE_DIGEST",
                    "文件摘要格式无效",
                    details={"fileName": name},
                )
            chunk_count = math.ceil(item.size / self.limits.resumable_chunk_bytes)
            total_chunks += chunk_count
            if total_chunks > self.limits.resumable_max_chunks:
                raise ResumableError(
                    413,
                    "CHUNK_LIMIT_EXCEEDED",
                    "分片数量超过限制",
                    details={"limit": self.limits.resumable_max_chunks},
                )
            canonical.append(
                {
                    "clientId": item.client_id.strip(),
                    "position": position,
                    "name": name,
                    "size": int(item.size),
                    "lastModified": int(item.last_modified),
                    "type": item.content_type or "application/octet-stream",
                    "sha256": sha,
                    "chunkCount": chunk_count,
                }
            )
        if len({item["clientId"] for item in canonical}) != len(canonical):
            raise ResumableError(409, "DUPLICATE_CLIENT_FILE_ID", "文件客户端 ID 重复")
        if any(not item["clientId"] or len(item["clientId"]) > 128 for item in canonical):
            raise ResumableError(400, "INVALID_CLIENT_FILE_ID", "文件客户端 ID 无效")

        fingerprint = hashlib.sha256(
            json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()
        current = self._now()
        expires_at = current + self.limits.resumable_ttl_seconds
        upload_id = uuid.uuid4().hex
        session_dir = self.session_directory(upload_id)
        self.cleanup_expired(now=current)
        conn = self._connect()
        try:
            with self._transaction(conn):
                existing = conn.execute(
                    "SELECT * FROM resumable_sessions WHERE student_id=? AND operation_id=?",
                    (student_id, operation_id),
                ).fetchone()
                if existing is not None:
                    if (
                        str(existing["assignment_id"]) != assignment_id
                        or str(existing["fingerprint"]) != fingerprint
                    ):
                        raise ResumableError(
                            409,
                            "RESUME_OPERATION_CONFLICT",
                            "该幂等操作 ID 已用于不同的作业或文件清单",
                        )
                    if str(existing["status"]) in {"expired", "cancelled"}:
                        raise ResumableError(
                            410,
                            "RESUME_UPLOAD_EXPIRED",
                            "断点上传已结束，请使用新的操作 ID 重新开始",
                        )
                    if str(existing["status"]) == "stale":
                        raise ResumableError(
                            409,
                            "STALE_UPLOAD",
                            "该上传已被更新版本替代",
                        )
                    return self._serialize_session(conn, existing)
                version = self._next_version(conn)
                conn.execute(
                    """
                    INSERT INTO resumable_sessions(
                        id, operation_id, student_id, assignment_id, course_id,
                        version, fingerprint, status, created_at, updated_at, expires_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        upload_id,
                        operation_id,
                        student_id,
                        assignment_id,
                        course_id,
                        version,
                        fingerprint,
                        "open",
                        current,
                        current,
                        expires_at,
                    ),
                )
                for item in canonical:
                    conn.execute(
                        """
                        INSERT INTO resumable_files(
                            session_id, file_id, position, client_id, name, size,
                            last_modified, content_type, sha256, chunk_size, chunk_count
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            upload_id,
                            uuid.uuid4().hex,
                            item["position"],
                            item["clientId"],
                            item["name"],
                            item["size"],
                            item["lastModified"],
                            item["type"],
                            item["sha256"],
                            self.limits.resumable_chunk_bytes,
                            item["chunkCount"],
                        ),
                    )
                row = conn.execute(
                    "SELECT * FROM resumable_sessions WHERE id=?", (upload_id,)
                ).fetchone()
        except BaseException:
            self._remove_session_directory(upload_id)
            raise
        else:
            session_dir.mkdir(parents=True, exist_ok=True)
        finally:
            conn.close()
        assert row is not None
        conn = self._connect()
        try:
            return self._serialize_session(conn, row)
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 分片
    # ------------------------------------------------------------------

    def get(self, upload_id: str, student_id: str, *, touch: bool = True) -> dict[str, Any]:
        current = self._now()
        self.cleanup_expired(now=current)
        conn = self._connect()
        try:
            with self._transaction(conn):
                row = self._load_session_row(conn, upload_id, student_id)
                if touch and row["status"] in {"open", "committing"}:
                    conn.execute(
                        "UPDATE resumable_sessions SET updated_at=?, expires_at=? WHERE id=?",
                        (
                            current,
                            current + self.limits.resumable_ttl_seconds,
                            upload_id,
                        ),
                    )
                    row = conn.execute(
                        "SELECT * FROM resumable_sessions WHERE id=?", (upload_id,)
                    ).fetchone()
                payload = self._serialize_session(conn, row)
        finally:
            conn.close()
        return payload

    def chunk_target(
        self, upload_id: str, file_id: str, student_id: str, chunk_index: int
    ) -> dict[str, Any]:
        current = self._now()
        self.cleanup_expired(now=current)
        conn = self._connect()
        try:
            row = self._load_session_row(conn, upload_id, student_id)
            if row["status"] != "open":
                raise ResumableError(409, "RESUME_NOT_OPEN", "当前上传状态不允许继续上传分片")
            file_row = conn.execute(
                "SELECT * FROM resumable_files WHERE session_id=? AND file_id=?",
                (upload_id, file_id),
            ).fetchone()
            if file_row is None:
                raise ResumableError(404, "RESUME_FILE_NOT_FOUND", "断点上传文件不存在")
            count = int(file_row["chunk_count"])
            if chunk_index < 0 or chunk_index >= count:
                raise ResumableError(
                    422,
                    "INVALID_CHUNK_INDEX",
                    "分片序号超出范围",
                    details={"chunkIndex": chunk_index, "chunkCount": count},
                )
            offset = chunk_index * int(file_row["chunk_size"])
            expected_size = min(int(file_row["chunk_size"]), int(file_row["size"]) - offset)
            return {
                "expectedSize": expected_size,
                "chunkSize": int(file_row["chunk_size"]),
                "chunkCount": count,
                "fileSha256": str(file_row["sha256"]),
            }
        finally:
            conn.close()

    def put_chunk(
        self,
        *,
        upload_id: str,
        file_id: str,
        student_id: str,
        chunk_index: int,
        data: bytes,
        chunk_sha256: str,
    ) -> dict[str, Any]:
        target = self.chunk_target(upload_id, file_id, student_id, chunk_index)
        expected_size = int(target["expectedSize"])
        if len(data) != expected_size:
            raise ResumableError(
                422,
                "INVALID_CHUNK_SIZE",
                "分片字节数与声明不一致",
                details={
                    "chunkIndex": chunk_index,
                    "expected": expected_size,
                    "received": len(data),
                },
            )
        digest = hashlib.sha256(data).hexdigest()
        provided = chunk_sha256.strip().lower()
        if not _valid_sha256(provided):
            raise ResumableError(422, "INVALID_CHUNK_DIGEST", "分片摘要格式无效")
        if digest != provided:
            raise ResumableError(422, "CHUNK_DIGEST_MISMATCH", "分片校验失败，请重传该分片")

        current = self._now()
        owner = uuid.uuid4().hex
        conn = self._connect()
        try:
            with self._transaction(conn):
                row = self._load_session_row(conn, upload_id, student_id)
                if row["status"] != "open":
                    raise ResumableError(409, "RESUME_NOT_OPEN", "当前上传状态不允许继续上传分片")
                existing = conn.execute(
                    """
                    SELECT * FROM resumable_chunks
                    WHERE session_id=? AND file_id=? AND chunk_index=?
                    """,
                    (upload_id, file_id, chunk_index),
                ).fetchone()
                if existing is not None:
                    same = (
                        int(existing["size"]) == len(data)
                        and str(existing["sha256"]) == digest
                    )
                    if str(existing["status"]) == "ready" and same:
                        conn.execute(
                            "UPDATE resumable_sessions SET updated_at=?, expires_at=? WHERE id=?",
                            (
                                current,
                                current + self.limits.resumable_ttl_seconds,
                                upload_id,
                            ),
                        )
                        row = conn.execute(
                            "SELECT * FROM resumable_sessions WHERE id=?", (upload_id,)
                        ).fetchone()
                        payload = self._serialize_session(conn, row)
                        return {
                            "duplicate": True,
                            "uploadId": upload_id,
                            "fileId": file_id,
                            "chunkIndex": chunk_index,
                            "uploadedBytes": payload["uploadedBytes"],
                            "file": next(
                                item for item in payload["files"] if item["fileId"] == file_id
                            ),
                        }
                    if str(existing["status"]) != "ready" and not same:
                        raise ResumableError(
                            409,
                            "CHUNK_CONFLICT",
                            "该分片正在上传或已存在不同内容，请勿混用不同文件",
                        )
                    if str(existing["status"]) == "ready":
                        raise ResumableError(
                            409,
                            "CHUNK_CONFLICT",
                            "同一分片已存在不同内容，请勿混用不同文件",
                        )
                    if float(existing["updated_at"]) + 120 > current:
                        raise ResumableError(
                            409, "CHUNK_IN_PROGRESS", "该分片已有请求正在上传，请稍后重试"
                        )
                conn.execute(
                    """
                    INSERT INTO resumable_chunks(
                        session_id, file_id, chunk_index, size, sha256, status, owner, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?)
                    ON CONFLICT(session_id, file_id, chunk_index) DO UPDATE SET
                        size=excluded.size, sha256=excluded.sha256, status='uploading',
                        owner=excluded.owner, updated_at=excluded.updated_at
                    """,
                    (
                        upload_id,
                        file_id,
                        chunk_index,
                        len(data),
                        digest,
                        "uploading",
                        owner,
                        current,
                    ),
                )
                conn.execute(
                    "UPDATE resumable_sessions SET updated_at=?, expires_at=? WHERE id=?",
                    (
                        current,
                        current + self.limits.resumable_ttl_seconds,
                        upload_id,
                    ),
                )
        finally:
            conn.close()

        file_dir = self._file_directory(upload_id, file_id)
        file_dir.mkdir(parents=True, exist_ok=True)
        final_path = self.chunk_path(upload_id, file_id, chunk_index)
        temp_path = file_dir / f".incoming-{owner}.part"
        try:
            with temp_path.open("wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, final_path)
            _fsync_directory(file_dir)
        except BaseException:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._abandon_chunk_claim(upload_id, file_id, chunk_index, owner)
            raise

        conn = self._connect()
        try:
            with self._transaction(conn):
                updated = conn.execute(
                    """
                    UPDATE resumable_chunks SET status='ready', owner=NULL, updated_at=?
                    WHERE session_id=? AND file_id=? AND chunk_index=? AND owner=?
                    """,
                    (self._now(), upload_id, file_id, chunk_index, owner),
                )
                if updated.rowcount != 1:
                    raise ResumableError(
                        409, "CHUNK_CLAIM_LOST", "分片上传状态已变化，请重新查询后重试"
                    )
                row = self._load_session_row(conn, upload_id, student_id)
                payload = self._serialize_session(conn, row)
                result = {
                    "duplicate": False,
                    "uploadId": upload_id,
                    "fileId": file_id,
                    "chunkIndex": chunk_index,
                    "uploadedBytes": payload["uploadedBytes"],
                    "file": next(item for item in payload["files"] if item["fileId"] == file_id),
                }
        finally:
            conn.close()
        return result

    def _abandon_chunk_claim(
        self, upload_id: str, file_id: str, chunk_index: int, owner: str
    ) -> None:
        try:
            conn = self._connect()
            with self._transaction(conn):
                conn.execute(
                    """
                    DELETE FROM resumable_chunks
                    WHERE session_id=? AND file_id=? AND chunk_index=?
                      AND owner=? AND status='uploading'
                    """,
                    (upload_id, file_id, chunk_index, owner),
                )
            conn.close()
        except Exception:
            return

    # ------------------------------------------------------------------
    # 整单校验
    # ------------------------------------------------------------------

    def _verify_and_assemble(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        output_dir: Path | None,
    ) -> list[dict[str, Any]]:
        upload_id = str(row["id"])
        files = self._file_rows(conn, upload_id)
        chunks = self._chunk_rows(conn, upload_id)
        chunks_by_file: dict[str, dict[int, sqlite3.Row]] = {}
        for chunk in chunks:
            if str(chunk["status"]) == "ready":
                chunks_by_file.setdefault(str(chunk["file_id"]), {})[
                    int(chunk["chunk_index"])
                ] = chunk
        result: list[dict[str, Any]] = []
        if output_dir is not None:
            output_dir.mkdir(parents=True, exist_ok=True)
        for file_row in files:
            file_id = str(file_row["file_id"])
            chunk_count = int(file_row["chunk_count"])
            ready = chunks_by_file.get(file_id, {})
            missing = [index for index in range(chunk_count) if index not in ready]
            if missing:
                raise ResumableError(
                    409,
                    "RESUME_INCOMPLETE",
                    "文件分片尚未上传完整",
                    details={"fileId": file_id, "missingChunks": missing},
                )
            whole = hashlib.sha256()
            written = 0
            target_path = (
                output_dir / f"{int(file_row['position']):03d}-{file_id}.assembled"
                if output_dir is not None
                else None
            )
            target_handle = target_path.open("wb") if target_path is not None else None
            try:
                for index in range(chunk_count):
                    chunk = ready[index]
                    path = self.chunk_path(upload_id, file_id, index)
                    try:
                        stat = path.stat()
                    except OSError as exc:
                        raise ResumableError(
                            409,
                            "CHUNK_MISSING_ON_DISK",
                            "分片文件已丢失，请重新上传该分片",
                            details={"fileId": file_id, "chunkIndex": index},
                        ) from exc
                    if stat.st_size != int(chunk["size"]):
                        raise ResumableError(
                            409,
                            "CHUNK_CORRUPT",
                            "分片字节数校验失败，请重传该分片",
                            details={"fileId": file_id, "chunkIndex": index},
                        )
                    chunk_digest = hashlib.sha256()
                    with path.open("rb") as source:
                        while True:
                            block = source.read(1024 * 1024)
                            if not block:
                                break
                            chunk_digest.update(block)
                            whole.update(block)
                            written += len(block)
                            if target_handle is not None:
                                target_handle.write(block)
                    if chunk_digest.hexdigest() != str(chunk["sha256"]):
                        raise ResumableError(
                            409,
                            "CHUNK_CORRUPT",
                            "分片 SHA-256 校验失败，请重传该分片",
                            details={"fileId": file_id, "chunkIndex": index},
                        )
                if target_handle is not None:
                    target_handle.flush()
                    os.fsync(target_handle.fileno())
            finally:
                if target_handle is not None:
                    target_handle.close()
            if written != int(file_row["size"]):
                raise ResumableError(
                    409,
                    "FILE_SIZE_MISMATCH",
                    "整文件字节数校验失败",
                    details={"fileId": file_id, "expected": int(file_row["size"]), "actual": written},
                )
            if whole.hexdigest() != str(file_row["sha256"]):
                raise ResumableError(
                    409,
                    "FILE_DIGEST_MISMATCH",
                    "整文件 SHA-256 校验失败；所选文件可能已变化，请重新选择",
                    details={"fileId": file_id},
                )
            result.append(
                {
                    "fileId": file_id,
                    "position": int(file_row["position"]),
                    "name": str(file_row["name"]),
                    "size": int(file_row["size"]),
                    "type": str(file_row["content_type"]),
                    "sha256": str(file_row["sha256"]),
                    "chunks": chunk_count,
                    "path": target_path,
                }
            )
        return result

    def assemble_verified(
        self, upload_id: str, student_id: str, output_dir: str | Path
    ) -> list[dict[str, Any]]:
        """将全部分片校验并拼装到指定临时目录，返回待存储文件清单。"""
        current = self._now()
        self.cleanup_expired(now=current)
        conn = self._connect()
        try:
            row = self._load_session_row(conn, upload_id, student_id)
            if str(row["status"]) != "committing":
                raise ResumableError(
                    409, "RESUME_NOT_COMMITTING", "上传尚未取得完成提交资格"
                )
            return self._verify_and_assemble(conn, row, output_dir=Path(output_dir))
        finally:
            conn.close()

    def verify(self, upload_id: str, student_id: str) -> dict[str, Any]:
        current = self._now()
        self.cleanup_expired(now=current)
        conn = self._connect()
        try:
            row = self._load_session_row(conn, upload_id, student_id)
            if str(row["status"]) != "completed":
                self._verify_and_assemble(conn, row, output_dir=None)
            payload = self._serialize_session(conn, row)
            payload["verified"] = True
            return payload
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 完成、取消与版本锁
    # ------------------------------------------------------------------

    def claim_completion(
        self, upload_id: str, student_id: str, *, lease_seconds: float = 900.0
    ) -> dict[str, Any]:
        current = self._now()
        self.cleanup_expired(now=current)
        lease_token = uuid.uuid4().hex
        conn = self._connect()
        try:
            with self._transaction(conn):
                row = self._load_session_row(conn, upload_id, student_id)
                if row["status"] == "completed":
                    return {"status": "completed", "receipt": self._receipt(row)}
                if row["status"] == "committing" and float(row["lease_until"] or 0) > current:
                    return {"status": "in_progress"}
                conn.execute(
                    """
                    UPDATE resumable_sessions
                    SET status='committing', lease_token=?, lease_until=?, updated_at=?,
                        expires_at=?
                    WHERE id=?
                    """,
                    (
                        lease_token,
                        current + lease_seconds,
                        current,
                        current + self.limits.resumable_ttl_seconds,
                        upload_id,
                    ),
                )
        finally:
            conn.close()
        return {"status": "claimed", "leaseToken": lease_token}

    def release_claim(self, upload_id: str, lease_token: str) -> None:
        conn = self._connect()
        try:
            with self._transaction(conn):
                conn.execute(
                    """
                    UPDATE resumable_sessions
                    SET status='open', lease_token=NULL, lease_until=NULL, updated_at=?
                    WHERE id=? AND status='committing' AND lease_token=?
                    """,
                    (self._now(), upload_id, lease_token),
                )
        finally:
            conn.close()

    def mark_stale(self, upload_id: str, lease_token: str) -> None:
        conn = self._connect()
        try:
            with self._transaction(conn):
                conn.execute(
                    """
                    UPDATE resumable_sessions
                    SET status='stale', lease_token=NULL, lease_until=NULL, updated_at=?
                    WHERE id=? AND status='committing' AND lease_token=?
                    """,
                    (self._now(), upload_id, lease_token),
                )
        finally:
            conn.close()
        self._remove_session_directory(upload_id)

    def _receipt(self, row: sqlite3.Row) -> dict[str, Any] | None:
        if not row["receipt_json"]:
            return None
        try:
            value = json.loads(str(row["receipt_json"]))
        except (TypeError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def latest_completed_version(
        self, conn: sqlite3.Connection, student_id: str, assignment_id: str
    ) -> tuple[int, dict[str, Any] | None]:
        row = conn.execute(
            """
            SELECT version, receipt_json FROM resumable_sessions
            WHERE student_id=? AND assignment_id=? AND status='completed'
            ORDER BY version DESC LIMIT 1
            """,
            (student_id, assignment_id),
        ).fetchone()
        if row is None:
            return 0, None
        try:
            receipt = json.loads(str(row["receipt_json"])) if row["receipt_json"] else None
        except (TypeError, ValueError):
            receipt = None
        return int(row["version"]), receipt if isinstance(receipt, dict) else None

    def check_can_finalize(
        self, upload_id: str, student_id: str, lease_token: str
    ) -> dict[str, Any]:
        conn = self._connect()
        try:
            row = self._load_session_row(conn, upload_id, student_id)
            if (
                row["status"] != "committing"
                or str(row["lease_token"] or "") != lease_token
            ):
                raise ResumableError(409, "COMPLETION_CLAIM_LOST", "完成请求已被其他请求接管")
            latest_version, latest_receipt = self.latest_completed_version(
                conn, student_id, str(row["assignment_id"])
            )
            if latest_version > int(row["version"]):
                return {
                    "can_finalize": False,
                    "latestReceipt": latest_receipt,
                    "latestVersion": latest_version,
                }
            return {"can_finalize": True}
        finally:
            conn.close()

    def mark_completed(
        self,
        upload_id: str,
        lease_token: str,
        receipt: Mapping[str, Any],
    ) -> bool:
        """标记完成并原子领取唯一一次通知资格；返回本次是否应发通知。"""
        current = self._now()
        serialized = json.dumps(dict(receipt), ensure_ascii=False, separators=(",", ":"))
        conn = self._connect()
        try:
            with self._transaction(conn):
                row = conn.execute(
                    "SELECT * FROM resumable_sessions WHERE id=?", (upload_id,)
                ).fetchone()
                if row is None:
                    raise ResumableError(404, "RESUME_UPLOAD_NOT_FOUND", "断点上传不存在")
                if row["status"] == "completed":
                    return False
                if (
                    row["status"] != "committing"
                    or str(row["lease_token"] or "") != lease_token
                ):
                    raise ResumableError(409, "COMPLETION_CLAIM_LOST", "完成请求已被其他请求接管")
                notified = int(row["notification_claimed"] or 0) == 0
                conn.execute(
                    """
                    UPDATE resumable_sessions
                    SET status='completed', receipt_json=?, completed_at=?,
                        updated_at=?, lease_token=NULL, lease_until=NULL,
                        notification_claimed=1
                    WHERE id=?
                    """,
                    (serialized, current, current, upload_id),
                )
        finally:
            conn.close()
        self._remove_session_directory(upload_id)
        return notified

    def recover_completed_receipt(
        self, upload_id: str, lease_token: str, receipt: Mapping[str, Any]
    ) -> bool:
        """业务库已提交但元数据未写入时的恢复路径；仍然只领取一次通知。"""
        return self.mark_completed(upload_id, lease_token, receipt)

    def cancel(self, upload_id: str, student_id: str) -> dict[str, Any]:
        current = self._now()
        self.cleanup_expired(now=current)
        conn = self._connect()
        try:
            with self._transaction(conn):
                row = self._load_session_row(conn, upload_id, student_id)
                if row["status"] == "completed":
                    raise ResumableError(
                        409,
                        "RESUME_ALREADY_COMPLETED",
                        "上传已完成，不能取消；如需重交请使用替换提交",
                    )
                if row["status"] == "committing" and float(row["lease_until"] or 0) > current:
                    raise ResumableError(
                        409,
                        "RESUME_COMPLETION_IN_PROGRESS",
                        "提交正在完成，暂不能取消",
                    )
                conn.execute(
                    """
                    UPDATE resumable_sessions
                    SET status='cancelled', lease_token=NULL, lease_until=NULL, updated_at=?
                    WHERE id=?
                    """,
                    (current, upload_id),
                )
        finally:
            conn.close()
        self._remove_session_directory(upload_id)
        return {"uploadId": upload_id, "status": "cancelled"}

    # ------------------------------------------------------------------
    # 完成提交的跨进程锁
    # ------------------------------------------------------------------

    def acquire_finalize_lock(
        self, student_id: str, assignment_id: str
    ) -> tuple[int, Path]:
        path = completion_lock_path(self.root, student_id, assignment_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        if fcntl is not None:
            fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            return fd, path
        lock = _THREAD_LOCKS.setdefault(str(path), threading.Lock())
        lock.acquire()
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        return fd, path

    def release_finalize_lock(self, handle: tuple[int, Path]) -> None:
        fd, path = handle
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
            if fcntl is None:  # pragma: no cover
                with _THREAD_LOCKS_GUARD:
                    lock = _THREAD_LOCKS.get(str(path))
                if lock is not None:
                    lock.release()

    @contextmanager
    def finalize_lock(
        self, student_id: str, assignment_id: str
    ) -> Iterator[None]:
        handle = self.acquire_finalize_lock(student_id, assignment_id)
        try:
            yield
        finally:
            self.release_finalize_lock(handle)
