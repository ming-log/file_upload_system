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
    for submission_id, raw_files in connection.execute(
        "SELECT id, files FROM submissions ORDER BY id"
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
                },
            )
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
    files: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "format": _BACKUP_FORMAT,
            "verified": True,
            "databaseSha256": self.database_sha256,
            "databaseBytes": self.database_bytes,
            "submissionCount": self.submission_count,
            "uniqueReferenceCount": self.unique_reference_count,
            "attachmentCount": self.attachment_count,
            "integrity": self.integrity,
            "foreignKeyViolations": self.foreign_key_violations,
        }


def _validate_destination_directory(path: Path, *, label: str) -> None:
    if path.exists() or path.is_symlink():
        raise BackupError(f"{label}已存在；拒绝覆盖")
    if not path.name or path.name in {".", ".."}:
        raise BackupError(f"{label}名称无效")


def _backup_manifest_digest_lines(database: Mapping[str, Any], files: list[Mapping[str, Any]]) -> str:
    lines = [f"{database['sha256']}  {database['path']}"]
    for item in sorted(files, key=lambda value: str(value["path"])):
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
            submission_count = _count_submissions(snapshot_connection)
        finally:
            snapshot_connection.close()

        manifest_files: list[dict[str, Any]] = []
        for index, storage_id in enumerate(sorted(references)):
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
                "files": manifest_files,
            },
        }
        _write_json_atomic(staging / _MANIFEST_NAME, manifest)
        sums = _backup_manifest_digest_lines(manifest["database"], manifest_files)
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
            "submissionCount": submission_count,
            "output": str(target),
        }
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def backup_verify(backup_dir: str | Path) -> BackupVerification:
    """Authenticate a backup's files, database and references without writing data."""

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
    if not isinstance(database_meta, Mapping) or not isinstance(attachments_meta, Mapping):
        raise BackupError("备份清单缺少数据库或附件元数据")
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
    if not isinstance(files_raw, list):
        raise BackupError("附件清单格式错误")
    expected_sums = _backup_manifest_digest_lines(database_meta, files_raw)
    sums_path = root / _SUMS_NAME
    if not sums_path.is_file() or sums_path.is_symlink():
        raise BackupError("缺少 SHA256SUMS")
    if sums_path.read_text(encoding="ascii", errors="strict") != expected_sums:
        raise BackupError("SHA256SUMS 与清单不一致")

    referenced: dict[str, dict[str, Any]] = {}
    for raw in files_raw:
        if not isinstance(raw, Mapping):
            raise BackupError("附件条目格式错误")
        storage_id = _safe_relative(raw.get("storageId"))
        relative = _safe_relative(raw.get("path"))
        if storage_id is None or relative is None:
            raise BackupError("附件清单包含不安全路径")
        if storage_id in referenced:
            raise BackupError("附件清单包含重复 storageId")
        attachment_path = _resolve_under(root, relative)
        if not attachment_path.is_file() or attachment_path.is_symlink():
            raise BackupError(f"附件缺失：{storage_id}")
        digest, size = _sha256_file(attachment_path)
        if size != raw.get("bytes") or digest != raw.get("sha256"):
            raise BackupError(f"附件摘要或字节数校验失败：{storage_id}")
        referenced[storage_id] = {
            "storageId": storage_id,
            "path": relative,
            "bytes": size,
            "sha256": digest,
            "declaredBytes": raw.get("declaredBytes"),
            "declaredSha256": raw.get("declaredSha256"),
        }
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
        referenced[storage_id]["declaredBytes"] = declared_bytes_raw
        referenced[storage_id]["declaredSha256"] = [value.lower() for value in declared_digests_raw]

    connection = _open_readonly_sqlite(database_file)
    try:
        integrity, foreign_keys = _database_integrity(connection)
        if integrity != "ok" or foreign_keys:
            raise BackupError("数据库快照完整性或外键检查失败")
        references = _references_from_connection(connection)
        submission_count = _count_submissions(connection)
    finally:
        connection.close()

    missing = sorted(set(references) - set(referenced))
    extra = sorted(set(referenced) - set(references))
    if missing:
        raise BackupError(f"数据库引用的附件未进入备份：{len(missing)} 个")
    if extra:
        raise BackupError(f"备份附件未被数据库引用：{len(extra)} 个")
    for storage_id, state in references.items():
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
        metadata_digests = {
            str(value).lower() for value in state["declaredSha256"]
        }
        if metadata_bytes and metadata_bytes != declared_bytes:
            raise BackupError(f"附件声明字节数清单不一致：{storage_id}")
        if metadata_digests and metadata_digests != declared_digests:
            raise BackupError(f"附件声明摘要清单不一致：{storage_id}")
    if int(attachments_meta.get("count", -1)) != len(referenced):
        raise BackupError("附件数量与清单不一致")

    return BackupVerification(
        backup_dir=root,
        database_sha256=db_digest,
        database_bytes=db_size,
        attachment_count=len(referenced),
        unique_reference_count=len(references),
        submission_count=submission_count,
        integrity=integrity,
        foreign_key_violations=foreign_keys,
        files=list(referenced.values()),
    )


def _copy_tree_attachments(
    verification: BackupVerification,
    *,
    destination_root: Path,
) -> int:
    for entry in verification.files:
        source = _resolve_under(verification.backup_dir, str(entry["path"]))
        storage_id = _safe_relative(entry.get("storageId")) if isinstance(entry, Mapping) else None
        if storage_id is None:
            raise BackupError("附件 storageId 不安全")
        target = _resolve_under(destination_root, storage_id)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        digest, size = _copy_existing_atomic(source, target)
        if digest != entry["sha256"] or size != entry["bytes"]:
            raise BackupError("恢复过程中附件校验失败")
    return len(verification.files)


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

        connection = _open_readonly_sqlite(restored_db)
        try:
            integrity, foreign_keys = _database_integrity(connection)
            if integrity != "ok" or foreign_keys:
                raise BackupError("恢复数据库完整性或外键检查失败")
            references = _references_from_connection(connection)
        finally:
            connection.close()
        restored_ids = {
            path.relative_to(storage_root).as_posix()
            for path in storage_root.rglob("*")
            if path.is_file() and not path.is_symlink()
        }
        if set(references) != restored_ids:
            raise BackupError("恢复后数据库引用与附件文件集合不一致")

        restore_manifest = {
            "format": "homework-upload-isolated-restore",
            "version": 1,
            "restoredAt": _utc_now()
            if now is None
            else datetime.fromtimestamp(now, timezone.utc).isoformat(),
            "databaseSha256": restored_digest,
            "attachmentCount": attachment_count,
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
            "submissionCount": verification.submission_count,
            "output": str(target),
        }
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
