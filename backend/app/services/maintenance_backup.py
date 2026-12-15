"""Offline SQLite + attachment backup, verification and isolated restore.

The operator-facing CLI lives in :mod:`app.maintenance`.  This module is
deliberately independent from application startup and never loads ``.env`` files.

Guarantees implemented here
---------------------------

* The database snapshot is created with the stdlib SQLite backup API.
* Every database attachment reference must resolve to a readable storage object;
  bytes and SHA-256 are recorded in a JSON manifest.
* Backup output is built in a sibling staging directory and only published by an
  atomic rename.  An existing destination is never overwritten.
* Restore authenticates the manifest, database integrity, every attachment digest,
  and all submission references before creating a new isolated directory.
* A failed verification/copy removes staging data and leaves the requested target
  absent; the existing source backup is never modified.

PostgreSQL/MinIO consistency procedures require external snapshot tooling and are
documented in ``docs/extensions/recovery.md``.  The executable local CLI only
claims SQLite + local/MinIO object export support; it does not claim to create a
PostgreSQL physical snapshot.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Mapping, Optional

__all__ = [
    "BackupError",
    "BackupVerification",
    "backup_create",
    "backup_verify",
    "backup_restore",
]

_MANIFEST_NAME = "manifest.json"
_SUMS_NAME = "SHA256SUMS"
_DATABASE_NAME = "database.sqlite3"
_ATTACHMENTS_DIR = "attachments"
_BACKUP_FORMAT = "homework-upload-offline-backup"
_BACKUP_VERSION = 1
_CHUNK_SIZE = 1024 * 1024
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class BackupError(RuntimeError):
    """Actionable backup/restore failure without echoing credentials."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_relative(value: object, *, allow_empty: bool = False) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return "" if allow_empty else None
    if text != value or len(text) > 1024 or _CONTROL_RE.search(text):
        return None
    if text.startswith("/") or "\\" in text:
        return None
    parts = text.split("/")
    if any(not part or part in {".", ".."} for part in parts):
        return None
    if PurePosixPath(text).as_posix() != text:
        return None
    return text


def _resolve_under(root: Path, relative: str) -> Path:
    safe = _safe_relative(relative)
    if safe is None:
        raise BackupError("备份清单包含不安全路径")
    candidate = (root / PurePosixPath(safe)).resolve()
    root_resolved = root.resolve()
    if candidate != root_resolved and root_resolved not in candidate.parents:
        raise BackupError("备份路径越界，已拒绝")
    return candidate


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as source:
        while True:
            block = source.read(_CHUNK_SIZE)
            if not block:
                break
            total += len(block)
            digest.update(block)
    return digest.hexdigest(), total


def _open_readonly_sqlite(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection


def _database_integrity(connection: sqlite3.Connection) -> tuple[str, int]:
    row = connection.execute("PRAGMA integrity_check").fetchone()
    integrity = str(row[0]) if row is not None else "unknown"
    foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
    return integrity, len(foreign_keys)


def _references_from_connection(connection: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    tables = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    if "submissions" not in tables:
        raise BackupError("SQLite 备份缺少 submissions 表，拒绝生成不完整备份")
    references: dict[str, dict[str, Any]] = {}
    malformed = 0
    for submission_id, assignment_id, raw_files in connection.execute(
        "SELECT id, assignment_id, files FROM submissions ORDER BY id"
    ):
        try:
            files = json.loads(raw_files) if isinstance(raw_files, str) else raw_files
        except (TypeError, ValueError):
            malformed += 1
            continue
        if not isinstance(files, list):
            malformed += 1
            continue
        for item in files:
            if not isinstance(item, Mapping):
                malformed += 1
                continue
            storage_id = _safe_relative(item.get("storageId"))
            if storage_id is None:
                malformed += 1
                continue
            state = references.setdefault(
                storage_id,
                {
                    "storageId": storage_id,
                    "names": set(),
                    "declaredBytes": set(),
                    "declaredSha256": set(),
                    "submissionIds": set(),
                    "assignmentIds": set(),
                },
            )
            state["assignmentIds"].add(str(assignment_id))
            name = item.get("name")
            if name:
                state["names"].add(str(name))
            size = item.get("size")
            if isinstance(size, int) and size >= 0:
                state["declaredBytes"].add(size)
            digest = item.get("sha256")
            if isinstance(digest, str) and re.fullmatch(r"[0-9a-fA-F]{64}", digest):
                state["declaredSha256"].add(digest.lower())
            state["submissionIds"].add(str(submission_id))
    if malformed:
        raise BackupError("提交附件元数据存在无法解析的引用，拒绝备份")
    return references


def _count_submissions(connection: sqlite3.Connection) -> int:
    try:
        return int(connection.execute("SELECT COUNT(*) FROM submissions").fetchone()[0])
    except sqlite3.Error as exc:
        raise BackupError("无法读取提交记录数量") from exc


def _reference_counts(references: Mapping[str, Mapping[str, Any]]) -> int:
    return sum(len(state.get("submissionIds", set())) for state in references.values())


def _archives_from_connection(
    connection: sqlite3.Connection,
) -> tuple[list[dict[str, Any]], set[str]]:
    """Read published archive packages and assignments with archived originals.

    The archive record is the source of truth: once ``archived_at`` is set, the
    original attachment bytes may legitimately have been removed after the ZIP was
    verified.  A still-published package is itself a required backup object.
    """

    tables = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    if "assignment_archives" not in tables:
        return [], set()
    columns = {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(assignment_archives)").fetchall()
    }
    if not {"assignment_id", "storage_id", "archived_at"}.issubset(columns):
        raise BackupError("assignment_archives 表结构不完整，拒绝备份")

    wanted = [
        "id",
        "assignment_id",
        "storage_id",
        "status",
        "sha256",
        "archive_size",
        "filename",
        "archived_at",
        "deleted_at",
    ]
    selected = [name for name in wanted if name in columns]
    rows = connection.execute(
        f"SELECT {', '.join(selected)} FROM assignment_archives ORDER BY id"
    ).fetchall()
    packages: list[dict[str, Any]] = []
    archived_assignment_ids: set[str] = set()
    seen: set[str] = set()
    for row in rows:
        raw = dict(row)
        assignment_id = str(raw.get("assignment_id") or "")
        archived_at = raw.get("archived_at")
        if archived_at is not None and assignment_id:
            archived_assignment_ids.add(assignment_id)
        storage_value = raw.get("storage_id")
        if not storage_value:
            continue
        storage_id = _safe_relative(storage_value)
        if storage_id is None:
            raise BackupError("归档记录包含不安全的 storageId，拒绝备份")
        status = str(raw.get("status") or "")
        deleted = raw.get("deleted_at") is not None or status == "deleted"
        if archived_at is None or deleted:
            continue
        if storage_id in seen:
            raise BackupError("归档记录包含重复 storageId，拒绝备份")
        digest_value = raw.get("sha256")
        if not (
            isinstance(digest_value, str)
            and re.fullmatch(r"[0-9a-fA-F]{64}", digest_value)
        ):
            raise BackupError("归档记录缺少有效 SHA-256，拒绝备份")
        size_value = raw.get("archive_size")
        if not isinstance(size_value, int) or isinstance(size_value, bool) or size_value < 0:
            raise BackupError("归档记录包含无效大小，拒绝备份")
        seen.add(storage_id)
        packages.append(
            {
                "id": str(raw.get("id") or ""),
                "assignmentId": assignment_id,
                "storageId": storage_id,
                "status": status,
                "declaredSha256": str(digest_value).lower() if digest_value else None,
                "declaredBytes": int(size_value) if size_value is not None else None,
                "filename": str(raw.get("filename") or PurePosixPath(storage_id).name),
            }
        )
    return packages, archived_assignment_ids


def _required_original_ids(
    references: Mapping[str, Mapping[str, Any]],
    archived_assignment_ids: set[str],
) -> set[str]:
    required: set[str] = set()
    for storage_id, state in references.items():
        assignment_ids = {str(value) for value in state.get("assignmentIds", set())}
        if not assignment_ids or not assignment_ids.issubset(archived_assignment_ids):
            required.add(storage_id)
    return required


def _open_storage_stream(storage: Any, storage_id: str) -> BinaryIO:
    opener = getattr(storage, "open_stream", None)
    if callable(opener):
        stream = opener(storage_id)
        if stream is not None:
            return stream  # type: ignore[no-any-return]
    loader = getattr(storage, "load", None)
    if callable(loader):
        data = loader(storage_id)
        if data is not None:
            import io

            return io.BytesIO(data)
    raise BackupError(f"附件缺失：{storage_id}")


def _write_stream_atomic(
    stream: BinaryIO,
    destination: Path,
    *,
    max_bytes: Optional[int] = None,
) -> tuple[str, int]:
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".attachment-", suffix=".part", dir=destination.parent)
    digest = hashlib.sha256()
    total = 0
    try:
        with os.fdopen(fd, "wb", closefd=True) as target:
            while True:
                block = stream.read(_CHUNK_SIZE)
                if not block:
                    break
                total += len(block)
                if max_bytes is not None and total > max_bytes:
                    raise BackupError("附件读取超过声明大小")
                digest.update(block)
                target.write(block)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, destination)
        return digest.hexdigest(), total
    except Exception:
        try:
            os.remove(temporary)
        except FileNotFoundError:
            pass
        raise
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _copy_existing_atomic(source: Path, destination: Path) -> tuple[str, int]:
    stream = source.open("rb")
    return _write_stream_atomic(stream, destination)


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".json-", suffix=".part", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as target:
            json.dump(payload, target, ensure_ascii=False, indent=2, sort_keys=True)
            target.write("\n")
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.remove(temporary)
        except FileNotFoundError:
            pass
        raise


def _fsync_directory(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _storage_backend(storage: Any) -> str:
    if getattr(storage, "base_dir", None):
        return "local"
    if getattr(storage, "bucket", None) and callable(getattr(storage, "_get_client", None)):
        return "minio"
    raise BackupError("不支持的存储适配器")


@dataclass
class BackupVerification:
    backup_dir: Path
    database_sha256: str
    database_bytes: int
    attachment_count: int
    unique_reference_count: int
    submission_count: int
    integrity: str
    foreign_key_violations: int
    archive_count: int = 0
    excluded_archived_original_count: int = 0
    files: list[dict[str, Any]] = field(default_factory=list)
    archive_files: list[dict[str, Any]] = field(default_factory=list)
    expected_storage_ids: set[str] = field(default_factory=set)

    def as_dict(self) -> dict[str, Any]:
        return {
            "format": _BACKUP_FORMAT,
            "verified": True,
            "databaseSha256": self.database_sha256,
            "databaseBytes": self.database_bytes,
            "submissionCount": self.submission_count,
            "uniqueReferenceCount": self.unique_reference_count,
            "attachmentCount": self.attachment_count,
            "archiveCount": self.archive_count,
            "excludedArchivedOriginalCount": self.excluded_archived_original_count,
            "integrity": self.integrity,
            "foreignKeyViolations": self.foreign_key_violations,
        }


def _authenticate_manifest_files(
    root: Path,
    raw_entries: list[Any],
    *,
    path_prefix: str,
    label: str,
    require_declared_attachment_fields: bool,
) -> dict[str, dict[str, Any]]:
    verified: dict[str, dict[str, Any]] = {}
    for raw in raw_entries:
        if not isinstance(raw, Mapping):
            raise BackupError(f"{label}条目格式错误")
        storage_id = _safe_relative(raw.get("storageId"))
        relative = _safe_relative(raw.get("path"))
        if storage_id is None or relative is None or not relative.startswith(path_prefix + "/"):
            raise BackupError(f"{label}清单包含不安全路径")
        if storage_id in verified:
            raise BackupError(f"{label}清单包含重复 storageId")
        target = _resolve_under(root, relative)
        if not target.is_file() or target.is_symlink():
            raise BackupError(f"{label}缺失：{storage_id}")
        digest, size = _sha256_file(target)
        expected_size = raw.get("bytes")
        expected_digest = raw.get("sha256")
        if size != expected_size or digest != expected_digest:
            raise BackupError(f"{label}摘要或字节数校验失败：{storage_id}")
        if not isinstance(expected_digest, str) or not re.fullmatch(
            r"[0-9a-fA-F]{64}", expected_digest
        ):
            raise BackupError(f"{label}摘要格式错误：{storage_id}")
        entry = {
            "storageId": storage_id,
            "path": relative,
            "bytes": size,
            "sha256": digest,
            "declaredBytes": raw.get("declaredBytes"),
            "declaredSha256": raw.get("declaredSha256"),
        }
        if require_declared_attachment_fields:
            declared_bytes_raw = raw.get("declaredBytes")
            declared_digests_raw = raw.get("declaredSha256")
            if not isinstance(declared_bytes_raw, list) or not all(
                isinstance(value, int) and value >= 0 for value in declared_bytes_raw
            ):
                raise BackupError("附件声明字节数清单格式错误")
            if not isinstance(declared_digests_raw, list) or not all(
                isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{64}", value)
                for value in declared_digests_raw
            ):
                raise BackupError("附件声明摘要清单格式错误")
            entry["declaredBytes"] = declared_bytes_raw
            entry["declaredSha256"] = [value.lower() for value in declared_digests_raw]
        else:
            declared_size = raw.get("declaredBytes")
            declared_digest = raw.get("declaredSha256")
            if declared_size is not None and (
                not isinstance(declared_size, int)
                or isinstance(declared_size, bool)
                or declared_size < 0
            ):
                raise BackupError(f"{label}声明字节数格式错误：{storage_id}")
            if declared_digest is not None and not (
                isinstance(declared_digest, str)
                and re.fullmatch(r"[0-9a-fA-F]{64}", declared_digest)
            ):
                raise BackupError(f"{label}声明摘要格式错误：{storage_id}")
            entry["declaredBytes"] = declared_size
            entry["declaredSha256"] = (
                str(declared_digest).lower() if declared_digest else None
            )
            entry["archiveId"] = raw.get("archiveId")
            entry["assignmentId"] = raw.get("assignmentId")
            entry["filename"] = raw.get("filename")
            entry["status"] = raw.get("status")
        verified[storage_id] = entry
    return verified


def _validate_destination_directory(path: Path, *, label: str) -> None:
    if path.exists() or path.is_symlink():
        raise BackupError(f"{label}已存在；拒绝覆盖")
    if not path.name or path.name in {".", ".."}:
        raise BackupError(f"{label}名称无效")


def _backup_manifest_digest_lines(
    database: Mapping[str, Any],
    files: list[Mapping[str, Any]],
    archives: list[Mapping[str, Any]] | None = None,
) -> str:
    lines = [f"{database['sha256']}  {database['path']}"]
    all_files = list(files) + list(archives or [])
    for item in sorted(all_files, key=lambda value: str(value["path"])):
        lines.append(f"{item['sha256']}  {item['path']}")
    return "\n".join(lines) + "\n"


def backup_create(
    *,
    database_path: str | Path,
    storage: Any,
    output_dir: str | Path,
    confirm_quiesced: bool = False,
    now: Optional[float] = None,
) -> dict[str, Any]:
    """Create an isolated offline backup directory.

    ``confirm_quiesced`` is deliberately explicit: SQLite's backup API protects the
    database snapshot, but only a quiesced system provides a matching attachment
    point in time.
    """

    if not confirm_quiesced:
        raise BackupError("必须确认已暂停业务写入与在途上传/导出后才能备份")
    source_db = Path(database_path).expanduser().resolve()
    target = Path(output_dir).expanduser().resolve()
    if not source_db.is_file() or source_db.is_symlink():
        raise BackupError("SQLite 源数据库不存在或不是普通文件")
    base_dir = getattr(storage, "base_dir", None)
    if base_dir:
        storage_root = Path(str(base_dir)).expanduser().resolve()
        if target == storage_root or storage_root in target.parents:
            raise BackupError("备份输出不能位于本地附件存储根目录内")
    _validate_destination_directory(target, label="备份目标目录")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.backup-", dir=target.parent))
    try:
        attachments_dir = staging / _ATTACHMENTS_DIR
        attachments_dir.mkdir(mode=0o700)
        snapshot = staging / _DATABASE_NAME
        source = _open_readonly_sqlite(source_db)
        try:
            integrity, foreign_keys = _database_integrity(source)
            if integrity != "ok":
                raise BackupError("源数据库完整性检查失败，拒绝备份")
            if foreign_keys:
                raise BackupError("源数据库存在外键违规，拒绝备份")
            target_connection = sqlite3.connect(str(snapshot), timeout=30.0)
            try:
                source.backup(target_connection)
                target_connection.commit()
            finally:
                target_connection.close()
        finally:
            source.close()

        snapshot_connection = _open_readonly_sqlite(snapshot)
        try:
            integrity, foreign_keys = _database_integrity(snapshot_connection)
            if integrity != "ok" or foreign_keys:
                raise BackupError("数据库快照完整性或外键检查失败")
            references = _references_from_connection(snapshot_connection)
            archive_packages, archived_assignment_ids = _archives_from_connection(
                snapshot_connection
            )
            submission_count = _count_submissions(snapshot_connection)
        finally:
            snapshot_connection.close()

        required_original_ids = _required_original_ids(
            references, archived_assignment_ids
        )
        excluded_original_ids = sorted(set(references) - required_original_ids)
        manifest_files: list[dict[str, Any]] = []
        for index, storage_id in enumerate(sorted(required_original_ids)):
            state = references[storage_id]
            basename = PurePosixPath(storage_id).name
            safe_basename = re.sub(r"[^A-Za-z0-9._-]", "_", basename)[:120] or "attachment"
            relative = f"{_ATTACHMENTS_DIR}/{index:06d}-{safe_basename}"
            destination = _resolve_under(staging, relative)
            stream = _open_storage_stream(storage, storage_id)
            declared_sizes = sorted(int(value) for value in state["declaredBytes"])
            expected_size = declared_sizes[0] if len(declared_sizes) == 1 else None
            digest, size = _write_stream_atomic(
                stream,
                destination,
                max_bytes=expected_size,
            )
            if expected_size is not None and size != expected_size:
                raise BackupError(f"附件字节数与数据库记录不一致：{storage_id}")
            declared_digests = sorted(str(value) for value in state["declaredSha256"])
            if declared_digests and digest not in declared_digests:
                raise BackupError(f"附件 SHA-256 与数据库记录不一致：{storage_id}")
            manifest_files.append(
                {
                    "storageId": storage_id,
                    "path": relative,
                    "bytes": size,
                    "sha256": digest,
                    "declaredBytes": declared_sizes,
                    "declaredSha256": declared_digests,
                    "originalNames": sorted(str(value) for value in state["names"]),
                    "submissionCount": len(state["submissionIds"]),
                }
            )

        manifest_archives: list[dict[str, Any]] = []
        archives_dir = staging / "archives"
        archives_dir.mkdir(mode=0o700)
        for index, package in enumerate(archive_packages):
            storage_id = str(package["storageId"])
            basename = PurePosixPath(str(package.get("filename") or storage_id)).name
            safe_basename = re.sub(r"[^A-Za-z0-9._-]", "_", basename)[:120] or "archive.zip"
            relative = f"archives/{index:06d}-{safe_basename}"
            destination = _resolve_under(staging, relative)
            stream = _open_storage_stream(storage, storage_id)
            expected_size = package.get("declaredBytes")
            digest, size = _write_stream_atomic(
                stream,
                destination,
                max_bytes=expected_size,
            )
            if expected_size is not None and size != expected_size:
                raise BackupError(f"归档包字节数与数据库记录不一致：{storage_id}")
            declared_digest = package.get("declaredSha256")
            if declared_digest and digest != str(declared_digest).lower():
                raise BackupError(f"归档包 SHA-256 与数据库记录不一致：{storage_id}")
            manifest_archives.append(
                {
                    "archiveId": package["id"],
                    "assignmentId": package["assignmentId"],
                    "storageId": storage_id,
                    "path": relative,
                    "bytes": size,
                    "sha256": digest,
                    "declaredBytes": expected_size,
                    "declaredSha256": declared_digest,
                    "filename": package.get("filename"),
                    "status": package.get("status"),
                }
            )

        db_digest, db_size = _sha256_file(snapshot)
        manifest: dict[str, Any] = {
            "format": _BACKUP_FORMAT,
            "version": _BACKUP_VERSION,
            "createdAt": _utc_now() if now is None else datetime.fromtimestamp(now, timezone.utc).isoformat(),
            "source": {"database": "sqlite", "storage": _storage_backend(storage)},
            "database": {
                "path": _DATABASE_NAME,
                "bytes": db_size,
                "sha256": db_digest,
                "integrity": integrity,
                "foreignKeyViolations": foreign_keys,
                "submissionCount": submission_count,
            },
            "attachments": {
                "count": len(manifest_files),
                "uniqueReferenceCount": len(references),
                "referenceCount": _reference_counts(references),
                "excludedArchivedOriginalIds": excluded_original_ids,
                "files": manifest_files,
            },
            "archives": {
                "count": len(manifest_archives),
                "files": manifest_archives,
            },
        }
        _write_json_atomic(staging / _MANIFEST_NAME, manifest)
        sums = _backup_manifest_digest_lines(
            manifest["database"], manifest_files, manifest_archives
        )
        (staging / _SUMS_NAME).write_text(sums, encoding="ascii")
        with (staging / _SUMS_NAME).open("rb") as sums_file:
            os.fsync(sums_file.fileno())
        _fsync_directory(staging)
        if target.exists() or target.is_symlink():
            raise BackupError("备份目标在生成期间出现；拒绝覆盖")
        os.replace(staging, target)
        _fsync_directory(target.parent)
        return {
            "status": "created",
            "databaseSha256": db_digest,
            "databaseBytes": db_size,
            "attachmentCount": len(manifest_files),
            "archiveCount": len(manifest_archives),
            "submissionCount": submission_count,
            "output": str(target),
        }
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def backup_verify(backup_dir: str | Path) -> BackupVerification:
    """Authenticate a backup's files, database, archive packages and references."""

    root = Path(backup_dir).expanduser().resolve()
    if not root.is_dir() or root.is_symlink():
        raise BackupError("备份目录不存在或不是普通目录")
    manifest_path = root / _MANIFEST_NAME
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise BackupError("缺少备份清单")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BackupError("备份清单无法解析") from exc
    if not isinstance(manifest, Mapping):
        raise BackupError("备份清单格式错误")
    if manifest.get("format") != _BACKUP_FORMAT or manifest.get("version") != _BACKUP_VERSION:
        raise BackupError("不支持的备份格式或版本")

    database_meta = manifest.get("database")
    attachments_meta = manifest.get("attachments")
    archives_meta = manifest.get("archives", {"count": 0, "files": []})
    if (
        not isinstance(database_meta, Mapping)
        or not isinstance(attachments_meta, Mapping)
        or not isinstance(archives_meta, Mapping)
    ):
        raise BackupError("备份清单缺少数据库、附件或归档元数据")
    database_relative = _safe_relative(database_meta.get("path"))
    if database_relative != _DATABASE_NAME:
        raise BackupError("数据库备份路径不安全")
    database_file = _resolve_under(root, database_relative)
    if not database_file.is_file() or database_file.is_symlink():
        raise BackupError("数据库快照缺失")
    db_digest, db_size = _sha256_file(database_file)
    if db_size != database_meta.get("bytes") or db_digest != database_meta.get("sha256"):
        raise BackupError("数据库快照字节数或 SHA-256 校验失败")

    files_raw = attachments_meta.get("files")
    archives_raw = archives_meta.get("files")
    if not isinstance(files_raw, list) or not isinstance(archives_raw, list):
        raise BackupError("附件或归档清单格式错误")
    expected_sums = _backup_manifest_digest_lines(database_meta, files_raw, archives_raw)
    sums_path = root / _SUMS_NAME
    if not sums_path.is_file() or sums_path.is_symlink():
        raise BackupError("缺少 SHA256SUMS")
    if sums_path.read_text(encoding="ascii", errors="strict") != expected_sums:
        raise BackupError("SHA256SUMS 与清单不一致")

    referenced = _authenticate_manifest_files(
        root,
        files_raw,
        path_prefix=_ATTACHMENTS_DIR,
        label="附件",
        require_declared_attachment_fields=True,
    )
    archived = _authenticate_manifest_files(
        root,
        archives_raw,
        path_prefix="archives",
        label="归档包",
        require_declared_attachment_fields=False,
    )
    if set(referenced) & set(archived):
        raise BackupError("附件与归档包 storageId 冲突")

    connection = _open_readonly_sqlite(database_file)
    try:
        integrity, foreign_keys = _database_integrity(connection)
        if integrity != "ok" or foreign_keys:
            raise BackupError("数据库快照完整性或外键检查失败")
        references = _references_from_connection(connection)
        archive_packages, archived_assignment_ids = _archives_from_connection(connection)
        submission_count = _count_submissions(connection)
    finally:
        connection.close()

    required_original_ids = _required_original_ids(references, archived_assignment_ids)
    missing = sorted(required_original_ids - set(referenced))
    extra = sorted(set(referenced) - required_original_ids)
    if missing:
        raise BackupError(f"数据库引用的附件未进入备份：{len(missing)} 个")
    if extra:
        raise BackupError(f"备份附件未被数据库引用：{len(extra)} 个")

    for storage_id, state in references.items():
        if storage_id not in required_original_ids:
            continue
        entry = referenced[storage_id]
        declared_bytes = {int(value) for value in (entry["declaredBytes"] or [])}
        declared_digests = {str(value).lower() for value in (entry["declaredSha256"] or [])}
        if declared_bytes and int(entry["bytes"]) not in declared_bytes:
            raise BackupError(f"附件字节数与数据库记录不一致：{storage_id}")
        if declared_digests and str(entry["sha256"]) not in declared_digests:
            raise BackupError(f"附件摘要与数据库记录不一致：{storage_id}")
        metadata_bytes = {
            int(value) for value in state["declaredBytes"] if isinstance(value, int)
        }
        metadata_digests = {str(value).lower() for value in state["declaredSha256"]}
        if metadata_bytes and metadata_bytes != declared_bytes:
            raise BackupError(f"附件声明字节数清单不一致：{storage_id}")
        if metadata_digests and metadata_digests != declared_digests:
            raise BackupError(f"附件声明摘要清单不一致：{storage_id}")

    expected_packages = {str(item["storageId"]): item for item in archive_packages}
    if set(archived) != set(expected_packages):
        raise BackupError("归档包集合与数据库记录不一致")
    for storage_id, package in expected_packages.items():
        entry = archived[storage_id]
        if entry.get("archiveId") != package["id"]:
            raise BackupError(f"归档包记录 ID 不一致：{storage_id}")
        declared_size = package.get("declaredBytes")
        if declared_size is not None and int(entry["bytes"]) != int(declared_size):
            raise BackupError(f"归档包字节数与数据库记录不一致：{storage_id}")
        declared_digest = package.get("declaredSha256")
        if declared_digest is not None and str(entry["sha256"]).lower() != str(
            declared_digest
        ).lower():
            raise BackupError(f"归档包摘要与数据库记录不一致：{storage_id}")
        manifest_declared_size = entry.get("declaredBytes")
        if manifest_declared_size is not None and int(manifest_declared_size) != int(
            entry["bytes"]
        ):
            raise BackupError(f"归档包清单声明大小不一致：{storage_id}")
        manifest_declared_digest = entry.get("declaredSha256")
        if manifest_declared_digest and str(manifest_declared_digest).lower() != str(
            entry["sha256"]
        ).lower():
            raise BackupError(f"归档包清单声明摘要不一致：{storage_id}")

    if int(attachments_meta.get("count", -1)) != len(referenced):
        raise BackupError("附件数量与清单不一致")
    if int(archives_meta.get("count", -1)) != len(archived):
        raise BackupError("归档包数量与清单不一致")

    expected_storage_ids = required_original_ids | set(archived)
    return BackupVerification(
        backup_dir=root,
        database_sha256=db_digest,
        database_bytes=db_size,
        attachment_count=len(referenced),
        unique_reference_count=len(references),
        submission_count=submission_count,
        integrity=integrity,
        foreign_key_violations=foreign_keys,
        archive_count=len(archived),
        excluded_archived_original_count=len(references) - len(required_original_ids),
        files=list(referenced.values()),
        archive_files=list(archived.values()),
        expected_storage_ids=expected_storage_ids,
    )


def _copy_tree_entries(
    verification: BackupVerification,
    entries: list[dict[str, Any]],
    *,
    destination_root: Path,
    label: str,
) -> int:
    for entry in entries:
        source = _resolve_under(verification.backup_dir, str(entry["path"]))
        storage_id = _safe_relative(entry.get("storageId")) if isinstance(entry, Mapping) else None
        if storage_id is None:
            raise BackupError(f"{label} storageId 不安全")
        target = _resolve_under(destination_root, storage_id)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        digest, size = _copy_existing_atomic(source, target)
        if digest != entry["sha256"] or size != entry["bytes"]:
            raise BackupError(f"恢复过程中{label}校验失败")
    return len(entries)


def _copy_tree_attachments(
    verification: BackupVerification,
    *,
    destination_root: Path,
) -> int:
    return _copy_tree_entries(
        verification,
        verification.files,
        destination_root=destination_root,
        label="附件",
    )


def backup_restore(
    *,
    backup_dir: str | Path,
    target_dir: str | Path,
    confirm_isolated_restore: bool = False,
    now: Optional[float] = None,
) -> dict[str, Any]:
    """Restore a verified backup to a brand-new isolated local directory."""

    if not confirm_isolated_restore:
        raise BackupError("必须确认目标是全新隔离目录后才能恢复")
    target = Path(target_dir).expanduser().resolve()
    backup_root = Path(backup_dir).expanduser().resolve()
    if target == backup_root or backup_root in target.parents:
        raise BackupError("恢复目标不能位于备份目录内部")
    _validate_destination_directory(target, label="恢复目标目录")
    verification = backup_verify(backup_dir)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.restore-", dir=target.parent))
    try:
        restored_db = staging / _DATABASE_NAME
        source_conn = _open_readonly_sqlite(verification.backup_dir / _DATABASE_NAME)
        target_conn = sqlite3.connect(str(restored_db), timeout=30.0)
        try:
            source_conn.backup(target_conn)
            target_conn.commit()
        finally:
            target_conn.close()
            source_conn.close()
        restored_digest, restored_size = _sha256_file(restored_db)
        if restored_digest != verification.database_sha256 or restored_size != verification.database_bytes:
            raise BackupError("恢复数据库副本校验失败")

        storage_root = staging / "storage"
        storage_root.mkdir(mode=0o700)
        attachment_count = _copy_tree_attachments(verification, destination_root=storage_root)
        archive_count = _copy_tree_entries(
            verification,
            verification.archive_files,
            destination_root=storage_root,
            label="归档包",
        )

        connection = _open_readonly_sqlite(restored_db)
        try:
            integrity, foreign_keys = _database_integrity(connection)
            if integrity != "ok" or foreign_keys:
                raise BackupError("恢复数据库完整性或外键检查失败")
            _references_from_connection(connection)
        finally:
            connection.close()
        restored_ids = {
            path.relative_to(storage_root).as_posix()
            for path in storage_root.rglob("*")
            if path.is_file() and not path.is_symlink()
        }
        if restored_ids != verification.expected_storage_ids:
            raise BackupError("恢复后数据库/归档引用与恢复文件集合不一致")

        restore_manifest = {
            "format": "homework-upload-isolated-restore",
            "version": 1,
            "restoredAt": _utc_now()
            if now is None
            else datetime.fromtimestamp(now, timezone.utc).isoformat(),
            "databaseSha256": restored_digest,
            "attachmentCount": attachment_count,
            "archiveCount": archive_count,
            "integrity": integrity,
            "foreignKeyViolations": foreign_keys,
        }
        _write_json_atomic(staging / "restore-manifest.json", restore_manifest)
        _fsync_directory(staging)
        if target.exists() or target.is_symlink():
            raise BackupError("恢复目标在生成期间出现；拒绝覆盖")
        os.replace(staging, target)
        _fsync_directory(target.parent)
        return {
            "status": "restored",
            "databaseSha256": restored_digest,
            "attachmentCount": attachment_count,
            "archiveCount": archive_count,
            "submissionCount": verification.submission_count,
            "output": str(target),
        }
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
