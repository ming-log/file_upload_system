"""严格、可验证的作业归档包生成服务。

本模块只负责：

* 从业务仓库捕获稳定、可 JSON 序列化的名单/提交/备注/附件快照；
* 将快照和附件以 ZIP64 流式写入候选归档包；
* 将候选包发布到隔离的正式归档前缀，并从正式存储回读、逐项校验；
* 对已发布对象做独立摘要与结构校验。

它**绝不删除学生原件**。所有失败路径只清理本次新建且尚未发布的候选对象；发布
后的对象也只有在校验失败、确定属于本次 ``attempt_id`` 时才移除。调用方必须先持久
化并提交归档记录，之后才能交给自己的原件清理状态机。

``capture_snapshot`` 的输出和 ``build_verified_archive`` 返回的 ``manifest`` 都是
纯 JSON 值。顶层 ``files`` 始终是平铺附件列表，并以稳定键排序；每项至少包含
``storageId``、``size``、``name``，同时带有学生、提交回执、备注和声明摘要等字段。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shutil
import tarfile
import tempfile
import zipfile
from collections import deque
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Callable

from app.core.clock import now_cn_naive

__all__ = [
    "ArchivePackageError",
    "ZSTD_MAGIC",
    "build_verified_archive",
    "capture_snapshot",
    "is_tar_zst_storage_id",
    "stream_tar_zst_as_zip",
    "verify_stored_archive",
]

_CHUNK_SIZE = 1024 * 1024
_MIB = 1024 * 1024
_GIB = 1024 * _MIB
_CAPACITY_RECHECK_BYTES = 16 * _MIB
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_ARCHIVE_FORMAT = "homework-upload-assignment-archive"
_ARCHIVE_VERSION = 1
_SNAPSHOT_VERSION = 1
_MANIFEST_NAME = "manifest.json"
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_ZIP_MAGICS = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
_STORAGE_FORMAT_TAR_ZST = "tar.zst"
_STORAGE_FORMAT_ZIP = "zip"


class ArchivePackageError(RuntimeError):
    """归档快照或压缩包无法安全生成/验证。"""


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default)).strip()))
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _archive_max_bytes() -> int:
    return _env_int("ARCHIVE_MAX_BYTES", 16 * _GIB, minimum=1)


def _capacity_reserve_bytes() -> int:
    return _env_int("ARCHIVE_CAPACITY_RESERVE_BYTES", 512 * _MIB, minimum=0)


def _archive_storage_format() -> str:
    raw = os.getenv("ARCHIVE_STORAGE_FORMAT", _STORAGE_FORMAT_TAR_ZST).strip().lower()
    if raw in {"tar.zst", "zst", "zstd", "tar+zstd"}:
        return _STORAGE_FORMAT_TAR_ZST
    if raw == "zip":
        return _STORAGE_FORMAT_ZIP
    return _STORAGE_FORMAT_TAR_ZST


def _archive_zstd_level() -> int:
    return min(19, _env_int("ARCHIVE_ZSTD_LEVEL", 10, minimum=1))


def _archive_download_zip_level() -> int:
    return min(9, _env_int("ARCHIVE_DOWNLOAD_ZIP_LEVEL", 1, minimum=0))


def is_tar_zst_storage_id(storage_id: str | None) -> bool:
    if not isinstance(storage_id, str):
        return False
    lowered = storage_id.strip().lower()
    return lowered.endswith(".tar.zst") or lowered.endswith(".tzst")


@contextmanager
def _open_zstd_writer(raw_sink: Any, *, level: int) -> Iterator[Any]:
    try:
        import zstandard as zstd

        params = zstd.ZstdCompressionParameters.from_level(
            level,
            enable_ldm=True,
            window_log=24,
            write_checksum=True,
        )
        compressor = zstd.ZstdCompressor(compression_params=params)
        with compressor.stream_writer(raw_sink, closefd=False) as writer:
            yield writer
        return
    except ModuleNotFoundError:
        pass
    from compression import zstd as stdlib_zstd

    options = {
        stdlib_zstd.CompressionParameter.compression_level: level,
        stdlib_zstd.CompressionParameter.enable_long_distance_matching: 1,
        stdlib_zstd.CompressionParameter.window_log: 24,
        stdlib_zstd.CompressionParameter.checksum_flag: 1,
    }
    with stdlib_zstd.ZstdFile(raw_sink, mode="wb", options=options) as writer:
        yield writer


@contextmanager
def _open_zstd_reader(raw_stream: BinaryIO) -> Iterator[Any]:
    try:
        import zstandard as zstd

        decompressor = zstd.ZstdDecompressor()
        with decompressor.stream_reader(
            raw_stream,
            read_across_frames=True,
            closefd=False,
        ) as reader:
            yield reader
        return
    except ModuleNotFoundError:
        pass
    from compression import zstd as stdlib_zstd

    with stdlib_zstd.ZstdFile(raw_stream, mode="rb") as reader:
        yield reader


def _iso_naive(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            # 项目业务时间统一为北京时间 naive。快照输入若意外带时区，按 UTC+8
            # 转换后去掉 tzinfo，避免 JSON 中混入本地时区偏移。
            from datetime import timedelta, timezone

            value = value.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
        return value.isoformat(timespec="seconds")
    return str(value)


def _text(value: Any, fallback: str = "") -> str:
    if value is None:
        return fallback
    return str(value)


def _safe_segment(value: Any, fallback: str = "_", *, limit: int = 120) -> str:
    text = _text(value, fallback).strip().replace("\\", "_").replace("/", "_")
    text = _CONTROL_RE.sub("_", text)
    for bad in (":", "*", "?", '"', "<", ">", "|"):
        text = text.replace(bad, "_")
    text = text.strip(". ")
    if len(text) > limit:
        stem = text[:limit]
        text = stem.rstrip(". ") or fallback
    return text or fallback


def _safe_storage_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text != value or len(text) > 1024 or _CONTROL_RE.search(text):
        return None
    if text.startswith("/") or "\\" in text:
        return None
    parts = text.split("/")
    if any(not part or part in {".", ".."} for part in parts):
        return None
    if PurePosixPath(text).as_posix() != text:
        return None
    return text


def _safe_member_path(value: Any) -> str | None:
    return _safe_storage_id(value)


def _valid_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value))


def _json_bytes(value: Any) -> bytes:
    return (
        json.dumps(
            value,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            separators=(",", ": "),
        )
        + "\n"
    ).encode("utf-8")


def _csv_bytes(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> bytes:
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\r\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow([_csv_safe_text(value) for value in row])
    return output.getvalue().encode("utf-8-sig")


def _csv_safe_text(value: Any) -> str:
    text = "" if value is None else str(value).replace("\x00", "")
    candidate = text.lstrip(" ")
    if candidate.startswith(("=", "+", "-", "@", "\t", "\r", "\n")):
        return "'" + text
    return text


def _obj_attr(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _student_sort_key(student: Any) -> tuple[str, str, str]:
    return (
        _text(_obj_attr(student, "student_id")),
        _text(_obj_attr(student, "name")),
        _text(_obj_attr(student, "id")),
    )


def _file_sort_key(item: Mapping[str, Any]) -> tuple[str, str, str, str, int]:
    return (
        _text(item.get("studentIdentifier")),
        _text(item.get("studentName")),
        _text(item.get("name")),
        _text(item.get("storageId")),
        int(item.get("declaredIndex", 0)),
    )


def _normalize_file(
    raw: Any,
    *,
    submission: Any,
    student: Any,
) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ArchivePackageError("提交附件元数据不是对象")
    storage_id = _safe_storage_id(raw.get("storageId"))
    if storage_id is None:
        raise ArchivePackageError("提交附件 storageId 缺失或不安全")
    size = raw.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise ArchivePackageError(f"附件声明大小无效：{storage_id}")
    name = _text(raw.get("name") or PurePosixPath(storage_id).name, "file")
    if not name.strip():
        raise ArchivePackageError(f"附件文件名无效：{storage_id}")
    declared_sha = raw.get("sha256")
    if declared_sha is not None and not _valid_sha256(declared_sha):
        raise ArchivePackageError(f"附件声明 SHA-256 无效：{storage_id}")
    return {
        "storageId": storage_id,
        "size": size,
        "name": name,
        "type": _text(raw.get("type") or Path(name).suffix, ""),
        "sha256": declared_sha.lower() if isinstance(declared_sha, str) else None,
        "submissionId": _text(_obj_attr(submission, "id")),
        "studentId": _text(_obj_attr(student, "id")),
        "studentIdentifier": _text(
            _obj_attr(student, "student_id") or _obj_attr(student, "account")
        ),
        "studentName": _text(
            _obj_attr(student, "name") or _obj_attr(student, "account")
        ),
        "submittedAt": _iso_naive(_obj_attr(submission, "submitted_at")),
        "comment": _text(_obj_attr(submission, "comment"), ""),
        "declaredIndex": 0,
    }


def capture_snapshot(repository: Any, assignment_id: str) -> dict[str, Any]:
    """捕获作业归档所需的完整、稳定且可 JSON 序列化的业务快照。

    快照包含课程、教师、班级名单、历史提交者、每个学生的最新有效提交、提交备注和
    回执编号。附件字节本身不会被读入内存；``files`` 是附件元数据的平铺列表。
    """

    assignment = repository.get_assignment(assignment_id)
    if assignment is None:
        raise ArchivePackageError("作业不存在，无法捕获归档快照")
    course = repository.get_course(_obj_attr(assignment, "course_id"))
    if course is None:
        raise ArchivePackageError("作业所属课程不存在")
    clazz = repository.get_class(_obj_attr(course, "class_id"))
    if clazz is None:
        raise ArchivePackageError("作业所属班级不存在")
    teacher = repository.get_user(_obj_attr(course, "teacher_id"))
    submissions = list(repository.list_submissions(assignment_id=assignment_id) or [])
    roster = list(repository.list_students(class_id=_obj_attr(clazz, "id")) or [])

    students_by_id: dict[str, Any] = {
        _text(_obj_attr(student, "id")): student for student in roster
    }
    for submission in submissions:
        student_id = _text(_obj_attr(submission, "student_id"))
        if not student_id or student_id in students_by_id:
            continue
        student = repository.get_user(student_id)
        if student is None:
            raise ArchivePackageError(f"提交记录引用的学生不存在：{student_id}")
        students_by_id[student_id] = student

    roster_ids = {_text(_obj_attr(student, "id")) for student in roster}
    students_sorted = sorted(students_by_id.values(), key=_student_sort_key)
    submissions_by_student: dict[str, Any] = {}
    for submission in submissions:
        student_id = _text(_obj_attr(submission, "student_id"))
        if student_id not in students_by_id:
            raise ArchivePackageError(f"提交记录学生不在快照名单中：{student_id}")
        # 数据模型约束同一学生同一作业仅一条；若迁移库意外出现多条，选择提交时间
        # 最晚、ID 最大的记录，保持确定性而不静默丢掉回执。
        current = submissions_by_student.get(student_id)
        if current is None or (
            _iso_naive(_obj_attr(submission, "submitted_at")) or "",
            _text(_obj_attr(submission, "id")),
        ) > (
            _iso_naive(_obj_attr(current, "submitted_at")) or "",
            _text(_obj_attr(current, "id")),
        ):
            submissions_by_student[student_id] = submission

    deadline = _iso_naive(_obj_attr(assignment, "deadline"))
    files: list[dict[str, Any]] = []
    submission_rows: list[dict[str, Any]] = []
    submitted_ids: set[str] = set()
    for student in students_sorted:
        student_id = _text(_obj_attr(student, "id"))
        submission = submissions_by_student.get(student_id)
        student_files: list[dict[str, Any]] = []
        if submission is not None:
            submitted_ids.add(student_id)
            raw_files = _obj_attr(submission, "files", [])
            if raw_files is None:
                raw_files = []
            if not isinstance(raw_files, list):
                raise ArchivePackageError(
                    f"提交附件元数据不是列表：{_text(_obj_attr(submission, 'id'))}"
                )
            for index, raw in enumerate(raw_files):
                item = _normalize_file(raw, submission=submission, student=student)
                item["declaredIndex"] = index
                student_files.append(item)
            student_files.sort(key=_file_sort_key)
            files.extend(student_files)
            late = False
            submitted_at = _iso_naive(_obj_attr(submission, "submitted_at"))
            if deadline and submitted_at:
                late = submitted_at > deadline
            submission_rows.append(
                {
                    "id": _text(_obj_attr(submission, "id")),
                    "studentId": student_id,
                    "studentIdentifier": _text(
                        _obj_attr(student, "student_id") or _obj_attr(student, "account")
                    ),
                    "studentName": _text(
                        _obj_attr(student, "name") or _obj_attr(student, "account")
                    ),
                    "submittedAt": submitted_at,
                    "late": late,
                    "comment": _text(_obj_attr(submission, "comment"), ""),
                    "fileCount": len(student_files),
                    "storageIds": [item["storageId"] for item in student_files],
                }
            )

    files.sort(key=_file_sort_key)
    submission_rows.sort(
        key=lambda row: (
            row["studentIdentifier"],
            row["studentName"],
            row["studentId"],
        )
    )
    students_snapshot: list[dict[str, Any]] = []
    for student in students_sorted:
        student_id = _text(_obj_attr(student, "id"))
        submission = submissions_by_student.get(student_id)
        student_files = [item for item in files if item["studentId"] == student_id]
        students_snapshot.append(
            {
                "id": student_id,
                "studentId": _text(_obj_attr(student, "student_id") or ""),
                "account": _text(_obj_attr(student, "account") or ""),
                "name": _text(_obj_attr(student, "name") or ""),
                "submitted": submission is not None,
                "historical": student_id not in roster_ids,
                "submissionId": _text(_obj_attr(submission, "id")) if submission else None,
                "submittedAt": (
                    _iso_naive(_obj_attr(submission, "submitted_at")) if submission else None
                ),
                "comment": _text(_obj_attr(submission, "comment"), "") if submission else "",
                "fileCount": len(student_files),
            }
        )

    unsubmitted = [
        {
            "studentId": row["id"],
            "studentIdentifier": row["studentId"],
            "name": row["name"],
        }
        for row in students_snapshot
        if not row["submitted"] and not row["historical"]
    ]
    snapshot: dict[str, Any] = {
        "version": _SNAPSHOT_VERSION,
        "assignment": {
            "id": _text(_obj_attr(assignment, "id")),
            "title": _text(_obj_attr(assignment, "title")),
            "content": _text(_obj_attr(assignment, "content"), ""),
            "deadline": deadline,
            "allowedExtensions": sorted(
                {
                    _text(value)
                    for value in (
                        _obj_attr(assignment, "allowed_extensions", []) or []
                    )
                }
            ),
            "maxFileSizeMb": int(_obj_attr(assignment, "max_file_size_mb", 0) or 0),
        },
        "course": {
            "id": _text(_obj_attr(course, "id")),
            "name": _text(_obj_attr(course, "name")),
            "semester": _text(_obj_attr(course, "semester")),
        },
        "class": {
            "id": _text(_obj_attr(clazz, "id")),
            "school": _text(_obj_attr(clazz, "school")),
            "grade": _text(_obj_attr(clazz, "grade")),
            "major": _text(_obj_attr(clazz, "major")),
        },
        "teacher": {
            "id": _text(_obj_attr(teacher, "id")),
            "account": _text(_obj_attr(teacher, "account")),
            "name": _text(_obj_attr(teacher, "name")),
            "email": _text(_obj_attr(teacher, "email")),
        },
        "roster": students_snapshot,
        "submissions": submission_rows,
        "unsubmitted": unsubmitted,
        "files": files,
        "summary": {
            "rosterCount": len(roster),
            "historicalSubmitterCount": len(students_snapshot) - len(roster),
            "submittedStudentCount": len(submitted_ids),
            "unsubmittedStudentCount": len(unsubmitted),
            "fileCount": len(files),
            "totalBytes": sum(int(item["size"]) for item in files),
        },
    }
    # 最后做一次 JSON 往返，确保调用方可以安全写入 Text/JSON 字段，且列表顺序不会
    # 因 ORM 集合/数据库返回顺序不同而变化。
    return json.loads(json.dumps(snapshot, ensure_ascii=False, sort_keys=True))


def _validate_snapshot(snapshot: Any) -> dict[str, Any]:
    if not isinstance(snapshot, Mapping):
        raise ArchivePackageError("归档快照必须是 JSON 对象")
    assignment = snapshot.get("assignment")
    course = snapshot.get("course")
    if not isinstance(assignment, Mapping) or not _text(assignment.get("id")):
        raise ArchivePackageError("归档快照缺少作业信息")
    if not isinstance(course, Mapping) or not _text(course.get("id")):
        raise ArchivePackageError("归档快照缺少课程信息")
    files = snapshot.get("files")
    if not isinstance(files, list):
        raise ArchivePackageError("归档快照 files 必须是平铺列表")
    if len(files) > 100_000:
        raise ArchivePackageError("归档附件数量超过安全上限")

    normalized_files: list[dict[str, Any]] = []
    for raw in files:
        if not isinstance(raw, Mapping):
            raise ArchivePackageError("归档快照附件项必须是对象")
        storage_id = _safe_storage_id(raw.get("storageId"))
        if storage_id is None:
            raise ArchivePackageError("归档快照附件 storageId 缺失或不安全")
        size = raw.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ArchivePackageError(f"归档快照附件大小无效：{storage_id}")
        name = _text(raw.get("name"))
        if not name.strip():
            raise ArchivePackageError(f"归档快照附件名称无效：{storage_id}")
        declared_sha = raw.get("sha256")
        if declared_sha is not None and not _valid_sha256(declared_sha):
            raise ArchivePackageError(f"归档快照附件摘要无效：{storage_id}")
        item = {
            "storageId": storage_id,
            "size": size,
            "name": name,
            "type": _text(raw.get("type"), ""),
            "sha256": declared_sha.lower() if isinstance(declared_sha, str) else None,
            "submissionId": _text(raw.get("submissionId")),
            "studentId": _text(raw.get("studentId")),
            "studentIdentifier": _text(raw.get("studentIdentifier")),
            "studentName": _text(raw.get("studentName")),
            "submittedAt": _iso_naive(raw.get("submittedAt")),
            "comment": _text(raw.get("comment"), ""),
            "declaredIndex": int(raw.get("declaredIndex", 0) or 0),
        }
        normalized_files.append(item)
    normalized_files.sort(key=_file_sort_key)
    result = dict(snapshot)
    result["files"] = normalized_files
    return result


def _unique_member(candidate: str, used: set[str]) -> str:
    candidate = _safe_member_path(candidate) or "附件/file"
    stem, suffix = os.path.splitext(candidate)
    value = candidate
    counter = 2
    while value.casefold() in used:
        value = f"{stem}({counter}){suffix}"
        counter += 1
    used.add(value.casefold())
    return value


def _attachment_member(item: Mapping[str, Any], used: set[str]) -> str:
    student = _safe_segment(
        f"{_text(item.get('studentIdentifier')) or '未知学号'}_"
        f"{_text(item.get('studentName')) or '未知姓名'}",
        "未知学生",
        limit=160,
    )
    filename = _safe_segment(item.get("name"), "file", limit=180)
    return _unique_member(f"附件/{student}/{filename}", used)


def _append_manifest_member(
    manifest: dict[str, Any],
    *,
    member: str,
    kind: str,
    data: bytes,
    extra: Mapping[str, Any] | None = None,
) -> None:
    entry: dict[str, Any] = {
        "path": member,
        "kind": kind,
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    if extra:
        entry.update(dict(extra))
    manifest["files"].append(entry)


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
            return io.BytesIO(data)
    raise ArchivePackageError(f"归档原件缺失：{storage_id}")


def _archive_temp_directory(storage: Any) -> str:
    explicit = os.getenv("ARCHIVE_TEMP_DIR", "").strip()
    if explicit:
        directory = Path(explicit).expanduser()
    else:
        base_dir = getattr(storage, "base_dir", None)
        if base_dir:
            directory = Path(str(base_dir)).expanduser() / ".archive-staging"
        else:
            directory = Path(tempfile.gettempdir()) / "homework-archive-staging"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return str(directory)


def _available_storage_bytes(storage: Any) -> int | None:
    checker = getattr(storage, "available_bytes", None)
    if callable(checker):
        try:
            value = checker()
            if value is None:
                return None
            return max(0, int(value))
        except Exception:
            return None
    base_dir = getattr(storage, "base_dir", None)
    if base_dir:
        try:
            return int(shutil.disk_usage(str(base_dir)).free)
        except OSError:
            return None
    return None


def _available_temp_bytes(temp_dir: str) -> int:
    try:
        return max(0, int(shutil.disk_usage(temp_dir).free))
    except OSError as exc:
        raise ArchivePackageError("无法读取归档临时目录可用空间") from exc


def _same_filesystem(first: str, second: str) -> bool:
    try:
        return os.stat(first).st_dev == os.stat(second).st_dev
    except OSError:
        return False


def _storage_temp_same_filesystem(storage: Any, temp_dir: str) -> bool:
    """Whether formal objects and the readback file compete for one disk.

    MinIO does not expose a trustworthy free-space API.  Production may place the
    MinIO data directory and the archive temporary directory on the same volume, so
    an unknown remote capacity is conservatively treated as same-filesystem.  An
    operator can override the assumption with ``ARCHIVE_STORAGE_TEMP_SAME_DISK``.
    """

    explicit = os.getenv("ARCHIVE_STORAGE_TEMP_SAME_DISK", "").strip()
    if explicit:
        return _env_bool("ARCHIVE_STORAGE_TEMP_SAME_DISK", True)
    base_dir = getattr(storage, "base_dir", None)
    if base_dir:
        return _same_filesystem(str(base_dir), temp_dir)
    if _available_storage_bytes(storage) is None:
        return True
    return False


def _check_capacity(
    storage: Any,
    required_bytes: int,
    *,
    streamed_writer: bool = True,
) -> None:
    """Preflight the complete first-build peak before reading any original.

    With a streaming writer on one filesystem, the published archive and its
    complete readback copy coexist briefly.  The official archive therefore needs
    two archive-size budgets plus the minimum free reserve.  A legacy adapter that
    first writes a local candidate needs a third copy during publication.
    """

    maximum = _archive_max_bytes()
    if required_bytes < 0 or required_bytes > maximum:
        raise ArchivePackageError("归档预计大小超过配置上限，已拒绝生成")
    temp_dir = _archive_temp_directory(storage)
    temp_free = _available_temp_bytes(temp_dir)
    reserve = _capacity_reserve_bytes()
    storage_free = _available_storage_bytes(storage)
    same_filesystem = _storage_temp_same_filesystem(storage, temp_dir)

    if same_filesystem or storage_free is None:
        copies = 2 if streamed_writer else 3
        required_peak = required_bytes * copies + reserve
        if temp_free < required_peak:
            raise ArchivePackageError(
                "归档临时目录可用空间不足，无法保证成品与回读副本峰值"
            )
        return

    storage_copies = 1 if streamed_writer else 2
    temp_copies = 1 if streamed_writer else 2
    if storage_free < required_bytes * storage_copies + reserve:
        raise ArchivePackageError("正式存储可用容量不足，已暂停归档任务")
    if temp_free < required_bytes * temp_copies + reserve:
        raise ArchivePackageError("归档临时目录可用空间不足，已暂停归档任务")


def _object_size_hint(storage: Any, storage_id: str) -> int | None:
    checker = getattr(storage, "object_size", None)
    if not callable(checker):
        return None
    try:
        value = checker(storage_id)
    except Exception:
        return None
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _readback_space_requirements(
    storage: Any,
    expected_size: int | None,
) -> tuple[str, int, int | None]:
    """Resolve temp directory and enforce per-readback free-space reserve."""

    maximum = _archive_max_bytes()
    if expected_size is not None and expected_size > maximum:
        raise ArchivePackageError("待回读归档对象超过配置大小上限")
    temp_dir = _archive_temp_directory(storage)
    temp_free = _available_temp_bytes(temp_dir)
    reserve = _capacity_reserve_bytes()
    if expected_size is not None:
        if temp_free < expected_size + reserve:
            raise ArchivePackageError("临时目录空间不足，已拒绝完整回读归档包")
        return temp_dir, reserve, expected_size
    if temp_free < reserve + _CHUNK_SIZE:
        raise ArchivePackageError("临时目录空间不足，已拒绝开始回读归档包")
    return temp_dir, reserve, None


def _estimated_archive_bytes(snapshot: Mapping[str, Any]) -> int:
    files = snapshot.get("files", [])
    original_size = sum(int(item.get("size", 0) or 0) for item in files)
    # 不可压缩数据可能比原始文件略大；为每个成员的 ZIP 元数据和文档预留空间。
    overhead = max(16 * _MIB, len(files) * _MIB + 2 * _MIB)
    return original_size + overhead


def _assert_callback(progress: Any) -> Callable[[int], None]:
    if not callable(progress):
        raise ArchivePackageError("progress 必须是接收整数百分比的回调")
    return progress


def _report_progress(progress: Callable[[int], None], value: int) -> None:
    percent = max(0, min(100, int(value)))
    progress(percent)


def _write_stream_member(
    zf: zipfile.ZipFile,
    member: str,
    stream: BinaryIO,
    expected_size: int,
    expected_sha256: str | None,
) -> tuple[int, str]:
    digest = hashlib.sha256()
    actual = 0
    try:
        with zf.open(member, "w", force_zip64=True) as target:
            while True:
                block = stream.read(_CHUNK_SIZE)
                if not block:
                    break
                actual += len(block)
                if actual > expected_size:
                    raise ArchivePackageError(
                        f"附件实际大小超过声明大小：{member}"
                    )
                digest.update(block)
                target.write(block)
    except ArchivePackageError:
        raise
    except Exception as exc:
        raise ArchivePackageError(f"读取或压缩附件失败：{member}") from exc
    finally:
        try:
            stream.close()
        except Exception:
            pass
    hexdigest = digest.hexdigest()
    if actual != expected_size:
        raise ArchivePackageError(f"附件实际大小与声明不一致：{member}")
    if expected_sha256 and hexdigest != expected_sha256:
        raise ArchivePackageError(f"附件 SHA-256 与提交回执不一致：{member}")
    return actual, hexdigest


def _materialize_verified_object(
    storage: Any,
    storage_id: str,
    expected_sha256: str,
) -> tuple[str, int]:
    """将正式存储对象回读至隔离临时文件并计算整包摘要。

    回读前先读取对象长度并预检临时目录；对象长度未知时也能在流式写入过程中
    持续检查最低磁盘余量。任何超限或空间不足都会在写入前后失败关闭，临时文件在
    异常路径删除，绝不会影响原件。
    """

    expected_size = _object_size_hint(storage, storage_id)
    temp_dir, reserve, known_size = _readback_space_requirements(
        storage, expected_size
    )
    fd, temp_path = tempfile.mkstemp(
        prefix="archive-verify-",
        suffix=".archive",
        dir=temp_dir,
    )
    digest = hashlib.sha256()
    size = 0
    stream: BinaryIO | None = None
    maximum = _archive_max_bytes()
    check_interval = _CHUNK_SIZE if known_size is None else _CAPACITY_RECHECK_BYTES
    next_capacity_check = 0
    try:
        stream = _open_storage_stream(storage, storage_id)
        with os.fdopen(fd, "wb") as target:
            while True:
                block = stream.read(_CHUNK_SIZE)
                if not block:
                    break
                projected = size + len(block)
                if projected > maximum:
                    raise ArchivePackageError("待回读归档对象超过配置大小上限")
                if known_size is not None and projected > known_size:
                    raise ArchivePackageError("待回读归档对象实际大小超过存储元数据")
                if size >= next_capacity_check:
                    temp_free = _available_temp_bytes(temp_dir)
                    if known_size is None:
                        required_free = reserve + len(block)
                    else:
                        required_free = reserve + max(
                            0, known_size - projected
                        ) + len(block)
                    if temp_free < required_free:
                        raise ArchivePackageError(
                            "回读过程中临时目录可用空间不足"
                        )
                    next_capacity_check = size + check_interval
                digest.update(block)
                target.write(block)
                size = projected
            target.flush()
            os.fsync(target.fileno())
        if known_size is not None and size != known_size:
            raise ArchivePackageError("正式归档对象实际大小与存储元数据不一致")
        actual_sha = digest.hexdigest()
        if expected_sha256 and actual_sha.lower() != expected_sha256.lower():
            raise ArchivePackageError("正式存储归档包整包 SHA-256 校验失败")
        return temp_path, size
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.remove(temp_path)
        except FileNotFoundError:
            pass
        raise
    finally:
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass



def _parse_and_validate_manifest(manifest_data: bytes) -> dict[str, Mapping[str, Any]] | None:
    manifest = json.loads(manifest_data.decode("utf-8"))
    if not isinstance(manifest, Mapping):
        return None
    if manifest.get("format") != _ARCHIVE_FORMAT:
        return None
    if manifest.get("version") != _ARCHIVE_VERSION:
        return None
    entries = manifest.get("files")
    if not isinstance(entries, list):
        return None

    expected_members: dict[str, Mapping[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            return None
        member = _safe_member_path(entry.get("path"))
        if member is None or member == _MANIFEST_NAME:
            return None
        if member in expected_members:
            return None
        size = entry.get("bytes")
        digest = entry.get("sha256")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0 or not _valid_sha256(digest):
            return None
        expected_members[member] = entry
    return expected_members


def _verify_materialized_zip_archive(temp_path: str) -> bool:
    try:
        with zipfile.ZipFile(temp_path, "r", allowZip64=True) as zf:
            infos = zf.infolist()
            names = [info.filename for info in infos]
            if len(names) != len({name.casefold() for name in names}):
                return False
            if _MANIFEST_NAME not in names:
                return False
            manifest_info = zf.getinfo(_MANIFEST_NAME)
            if manifest_info.is_dir() or manifest_info.file_size > 16 * _MIB:
                return False
            expected_members = _parse_and_validate_manifest(zf.read(_MANIFEST_NAME))
            if expected_members is None:
                return False

            actual_members = set(names) - {_MANIFEST_NAME}
            if actual_members != set(expected_members):
                return False
            for member, entry in expected_members.items():
                info = zf.getinfo(member)
                if info.is_dir() or info.file_size != int(entry["bytes"]):
                    return False
                # 显式拒绝符号链接和加密条目；归档内只允许普通文件。
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    return False
                digest = hashlib.sha256()
                actual = 0
                with zf.open(member, "r") as source:
                    while True:
                        block = source.read(_CHUNK_SIZE)
                        if not block:
                            break
                        actual += len(block)
                        if actual > int(entry["bytes"]):
                            return False
                        digest.update(block)
                if actual != int(entry["bytes"]):
                    return False
                if digest.hexdigest() != str(entry["sha256"]).lower():
                    return False
        # The whole-object SHA-256 was already verified while streaming the
        # formal object into this isolated temporary file.
        return True
    except Exception:
        return False


def _verify_materialized_tar_zst_archive(temp_path: str) -> bool:
    try:
        seen_folded: set[str] = set()
        observed: dict[str, tuple[int, str]] = {}
        manifest_data: bytes | None = None
        with open(temp_path, "rb") as raw:
            with _open_zstd_reader(raw) as zstd_stream:
                with tarfile.open(fileobj=zstd_stream, mode="r|") as tf:
                    for info in tf:
                        # 显式拒绝目录、符号链接、硬链接和设备节点，只允许普通文件。
                        if not info.isreg():
                            return False
                        member = _safe_member_path(info.name)
                        if member is None:
                            return False
                        folded = member.casefold()
                        if folded in seen_folded:
                            return False
                        seen_folded.add(folded)
                        source = tf.extractfile(info)
                        if source is None:
                            return False
                        if member == _MANIFEST_NAME:
                            if info.size > 16 * _MIB:
                                return False
                            data = source.read(16 * _MIB + 1)
                            if len(data) != info.size or len(data) > 16 * _MIB:
                                return False
                            manifest_data = data
                            continue
                        digest = hashlib.sha256()
                        actual = 0
                        while True:
                            block = source.read(_CHUNK_SIZE)
                            if not block:
                                break
                            actual += len(block)
                            if actual > info.size:
                                return False
                            digest.update(block)
                        if actual != info.size:
                            return False
                        observed[member] = (actual, digest.hexdigest())
                # 排空剩余 Zstd 帧数据以触发帧尾校验和检查。
                while zstd_stream.read(_CHUNK_SIZE):
                    pass
        if manifest_data is None:
            return False
        expected_members = _parse_and_validate_manifest(manifest_data)
        if expected_members is None:
            return False
        if set(observed) != set(expected_members):
            return False
        for member, entry in expected_members.items():
            actual_size, actual_sha = observed[member]
            if actual_size != int(entry["bytes"]):
                return False
            if actual_sha != str(entry["sha256"]).lower():
                return False
        return True
    except Exception:
        return False


def _verify_materialized_archive(temp_path: str) -> bool:
    try:
        with open(temp_path, "rb") as fh:
            magic = fh.read(4)
    except OSError:
        return False
    if magic == ZSTD_MAGIC:
        return _verify_materialized_tar_zst_archive(temp_path)
    if magic in _ZIP_MAGICS:
        return _verify_materialized_zip_archive(temp_path)
    return False


def verify_stored_archive(storage: Any, storage_id: str, sha256: str) -> bool:
    """从正式存储回读归档包，验证整包摘要、路径、数量、长度和逐项摘要。

    该函数只返回布尔值并吞掉底层异常；任何异常都返回 ``False``，从而确保调用方
    不会因验证基础设施故障而获准删除原件。
    """

    temp_path: str | None = None
    try:
        if _safe_storage_id(storage_id) is None or not _valid_sha256(sha256):
            return False
        temp_path, _size = _materialize_verified_object(storage, storage_id, sha256)
        return _verify_materialized_archive(temp_path)
    except Exception:
        return False
    finally:
        if temp_path:
            try:
                os.remove(temp_path)
            except OSError:
                pass


def _assignment_filename(snapshot: Mapping[str, Any]) -> str:
    assignment = snapshot["assignment"]
    course = snapshot["course"]
    title = _safe_segment(assignment.get("title"), "作业", limit=80)
    course_name = _safe_segment(course.get("name"), "课程", limit=60)
    deadline_raw = _text(assignment.get("deadline"), "")
    deadline = deadline_raw[:10].replace("-", "") or "未设置截止"
    short_id = re.sub(r"[^0-9A-Za-z_-]", "", _text(assignment.get("id")))[:8] or "assignment"
    return f"{course_name}_{title}_{deadline}_{short_id}.zip"


def _description(snapshot: Mapping[str, Any], generated_at: str) -> str:
    assignment = snapshot["assignment"]
    course = snapshot["course"]
    clazz = snapshot.get("class") if isinstance(snapshot.get("class"), Mapping) else {}
    teacher = snapshot.get("teacher") if isinstance(snapshot.get("teacher"), Mapping) else {}
    summary = snapshot.get("summary") if isinstance(snapshot.get("summary"), Mapping) else {}
    return (
        "作业归档说明\n"
        "================\n"
        f"课程：{_text(course.get('name'))}\n"
        f"作业：{_text(assignment.get('title'))}\n"
        f"班级：{_text(clazz.get('school'))} / {_text(clazz.get('grade'))} / "
        f"{_text(clazz.get('major'))}\n"
        f"任课教师：{_text(teacher.get('name') or teacher.get('account'))}\n"
        f"截止时间：{_text(assignment.get('deadline'))}\n"
        f"归档生成时间：{generated_at}\n"
        f"名单人数：{int(summary.get('rosterCount', 0) or 0)}\n"
        f"提交人数：{int(summary.get('submittedStudentCount', 0) or 0)}\n"
        f"未交人数：{int(summary.get('unsubmittedStudentCount', 0) or 0)}\n"
        f"附件数量：{int(summary.get('fileCount', 0) or 0)}\n"
        "\n作业说明：\n"
        f"{_text(assignment.get('content'), '')}\n"
        "\n本归档包由系统在作业截止后生成并逐项校验；manifest.json 保存完整名单、"
        "提交回执、备注与文件摘要。\n"
    )


class _HashingSink:
    """Forward-only ZIP sink that hashes exactly the bytes sent to storage."""

    def __init__(self, raw: Any) -> None:
        self.raw = raw
        self.digest = hashlib.sha256()
        self.bytes_written = 0

    def write(self, data: bytes) -> int:
        written = self.raw.write(data)
        if written != len(data):
            raise OSError("storage writer accepted only part of ZIP block")
        self.bytes_written += written
        self.digest.update(data)
        return written

    def tell(self) -> int:
        return self.bytes_written

    def flush(self) -> None:
        flush = getattr(self.raw, "flush", None)
        if callable(flush):
            flush()

    def seekable(self) -> bool:
        # Even local storage is consumed as a forward-only stream.  This keeps the
        # producer bytes identical to the uploaded bytes and exercises ZIP64 data
        # descriptors instead of seeking back to patch headers.
        return False

    def seek(self, _offset: int, _whence: int = 0) -> int:
        raise OSError("archive stream is forward-only")

    @property
    def closed(self) -> bool:
        return bool(getattr(self.raw, "closed", False))


def _archive_members(
    normalized: Mapping[str, Any],
    generated_at: str,
) -> tuple[list[tuple[str, str, bytes, dict[str, Any] | None]], dict[str, Any], str]:
    manifest: dict[str, Any] = {
        "format": _ARCHIVE_FORMAT,
        "version": _ARCHIVE_VERSION,
        "generatedAt": generated_at,
        "archiveFilename": _assignment_filename(normalized),
        "snapshot": dict(normalized),
        "files": [],
    }
    used: set[str] = set()
    members: list[tuple[str, str, bytes, dict[str, Any] | None]] = []

    description_name = _unique_member("作业说明.txt", used)
    description = _description(normalized, generated_at)
    members.append(
        (description_name, "description", description.encode("utf-8"), None)
    )

    roster_rows = []
    roster = normalized.get("roster", [])
    if isinstance(roster, list):
        for student in roster:
            if not isinstance(student, Mapping):
                continue
            roster_rows.append(
                [
                    student.get("studentId"),
                    student.get("name"),
                    "已提交" if student.get("submitted") else "未提交",
                    student.get("submittedAt") or "",
                    "是"
                    if student.get("submitted")
                    and student.get("submittedAt")
                    and normalized["assignment"].get("deadline")
                    and student.get("submittedAt")
                    > normalized["assignment"].get("deadline")
                    else "否",
                    student.get("fileCount") if student.get("submitted") else 0,
                    student.get("submissionId") or "",
                    student.get("comment") or "",
                ]
            )
    roster_name = _unique_member("全班提交情况.csv", used)
    members.append(
        (
            roster_name,
            "roster",
            _csv_bytes(
                [
                    "学号",
                    "姓名",
                    "提交状态",
                    "提交时间",
                    "是否迟交",
                    "文件数",
                    "回执编号",
                    "备注",
                ],
                roster_rows,
            ),
            None,
        )
    )

    unsubmitted_rows = []
    unsubmitted = normalized.get("unsubmitted", [])
    if isinstance(unsubmitted, list):
        for student in unsubmitted:
            if isinstance(student, Mapping):
                unsubmitted_rows.append(
                    [student.get("studentIdentifier"), student.get("name")]
                )
    unsubmitted_name = _unique_member("未交名单.csv", used)
    members.append(
        (
            unsubmitted_name,
            "unsubmitted",
            _csv_bytes(["学号", "姓名"], unsubmitted_rows),
            None,
        )
    )

    for item in normalized["files"]:
        member = _attachment_member(item, used)
        members.append((member, "attachment", b"", dict(item)))
    return members, manifest, manifest["archiveFilename"]


def _storage_object_filename(download_filename: str, storage_format: str) -> str:
    if storage_format != _STORAGE_FORMAT_TAR_ZST:
        return download_filename
    if download_filename.lower().endswith(".zip"):
        return download_filename[:-4] + ".tar.zst"
    return download_filename + ".tar.zst"


def _archive_mtime_seconds(generated_at: str) -> int:
    try:
        dt = datetime.fromisoformat(generated_at)
        return max(0, int(dt.timestamp()))
    except (TypeError, ValueError, OverflowError):
        return 0


class _VerifiedSizingReader:
    """流式读取原件并实时计算 SHA-256，供 tarfile.addfile 边读边写。"""

    def __init__(self, stream: BinaryIO, expected_size: int) -> None:
        self._stream = stream
        self._expected_size = expected_size
        self.digest = hashlib.sha256()
        self.actual = 0

    def read(self, size: int = -1) -> bytes:
        block = self._stream.read(size)
        if block:
            self.actual += len(block)
            self.digest.update(block)
        return block


def _make_tarinfo(name: str, size: int, mtime: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name=name)
    info.size = size
    info.mtime = mtime
    info.mode = 0o644
    info.type = tarfile.REGTYPE
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    return info


def _write_tar_stream_member(
    tf: tarfile.TarFile,
    member: str,
    stream: BinaryIO,
    expected_size: int,
    expected_sha256: str | None,
    mtime: int,
) -> tuple[int, str]:
    reader = _VerifiedSizingReader(stream, expected_size)
    try:
        info = _make_tarinfo(member, expected_size, mtime)
        tf.addfile(info, fileobj=reader)
        trailing = stream.read(1)
        if trailing:
            raise ArchivePackageError(f"附件实际大小超过声明大小：{member}")
    except ArchivePackageError:
        raise
    except OSError as exc:
        if reader.actual != expected_size:
            raise ArchivePackageError(f"附件实际大小与声明不一致：{member}") from exc
        raise ArchivePackageError(f"读取或压缩附件失败：{member}") from exc
    except Exception as exc:
        raise ArchivePackageError(f"读取或压缩附件失败：{member}") from exc
    finally:
        try:
            stream.close()
        except Exception:
            pass
    hexdigest = reader.digest.hexdigest()
    if reader.actual != expected_size:
        raise ArchivePackageError(f"附件实际大小与声明不一致：{member}")
    if expected_sha256 and hexdigest != expected_sha256:
        raise ArchivePackageError(f"附件 SHA-256 与提交回执不一致：{member}")
    return reader.actual, hexdigest


def _write_tar_zst_archive_stream(
    target: Any,
    *,
    storage: Any,
    normalized: Mapping[str, Any],
    members: list[tuple[str, str, bytes, dict[str, Any] | None]],
    manifest: dict[str, Any],
    progress: Callable[[int], None],
    mtime: int,
) -> tuple[int, int]:
    original_size = 0
    file_count = 0
    total_files = max(1, len(normalized["files"]))
    manifest["storageFormat"] = _STORAGE_FORMAT_TAR_ZST
    with _open_zstd_writer(target, level=_archive_zstd_level()) as zstd_writer:
        with tarfile.open(
            fileobj=zstd_writer,
            mode="w|",
            format=tarfile.PAX_FORMAT,
        ) as tf:
            for member, kind, data, extra in members:
                if kind != "attachment":
                    info = _make_tarinfo(member, len(data), mtime)
                    tf.addfile(info, fileobj=io.BytesIO(data))
                    _append_manifest_member(
                        manifest,
                        member=member,
                        kind=kind,
                        data=data,
                    )
                    continue
                assert extra is not None
                stream = _open_storage_stream(storage, str(extra["storageId"]))
                actual_size, actual_sha = _write_tar_stream_member(
                    tf,
                    member,
                    stream,
                    int(extra["size"]),
                    extra.get("sha256"),
                    mtime,
                )
                original_size += actual_size
                file_count += 1
                _append_manifest_member(
                    manifest,
                    member=member,
                    kind=kind,
                    data=b"",
                    extra={
                        **extra,
                        "bytes": actual_size,
                        "sha256": actual_sha,
                        "declaredSha256": extra.get("sha256"),
                    },
                )
                _report_progress(progress, 1 + int(98 * file_count / total_files))

            normalized_summary = (
                normalized.get("summary")
                if isinstance(normalized.get("summary"), Mapping)
                else {}
            )
            manifest["summary"] = {
                "fileCount": file_count,
                "originalSize": original_size,
                "rosterCount": int(normalized_summary.get("rosterCount", 0) or 0),
                "submittedStudentCount": int(
                    normalized_summary.get("submittedStudentCount", 0) or 0
                ),
            }
            manifest_bytes = _json_bytes(manifest)
            tf.addfile(
                _make_tarinfo(_MANIFEST_NAME, len(manifest_bytes), mtime),
                fileobj=io.BytesIO(manifest_bytes),
            )
    return original_size, file_count


class _ChunkBufferSink:
    """无线程、零落盘的前向流缓冲，供 ZipFile 写入并按块吐出给 HTTP 响应。"""

    def __init__(self) -> None:
        self._chunks: deque[bytes] = deque()
        self._pos = 0

    def write(self, data: bytes) -> int:
        if data:
            self._chunks.append(bytes(data))
            self._pos += len(data)
        return len(data)

    def tell(self) -> int:
        return self._pos

    def flush(self) -> None:
        pass

    def seekable(self) -> bool:
        return False

    def seek(self, _offset: int, _whence: int = 0) -> int:
        raise OSError("zip response stream is forward-only")

    def drain(self) -> Iterator[bytes]:
        while self._chunks:
            yield self._chunks.popleft()


def _zip_date_time(mtime: float | int) -> tuple[int, int, int, int, int, int]:
    try:
        dt = datetime.fromtimestamp(mtime)
        if dt.year < 1980:
            return (1980, 1, 1, 0, 0, 0)
        return (dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)
    except (OSError, OverflowError, ValueError):
        return (1980, 1, 1, 0, 0, 0)


def stream_tar_zst_as_zip(
    raw_stream: BinaryIO,
    *,
    chunk_size: int = 256 * 1024,
    compresslevel: int | None = None,
) -> Iterator[bytes]:
    """将存储中的 .tar.zst 归档流式实时转为标准 ZIP64 字节流。

    全程单线程、无临时落盘、内存恒定，确保教师和管理员下载到的始终是标准 .zip 文件。
    """

    level = (
        _archive_download_zip_level()
        if compresslevel is None
        else max(0, min(9, int(compresslevel)))
    )
    compression = zipfile.ZIP_STORED if level == 0 else zipfile.ZIP_DEFLATED
    sink = _ChunkBufferSink()
    zip_kwargs: dict[str, Any] = {
        "mode": "w",
        "compression": compression,
        "allowZip64": True,
    }
    if compression == zipfile.ZIP_DEFLATED:
        zip_kwargs["compresslevel"] = level
    try:
        with zipfile.ZipFile(sink, **zip_kwargs) as zf:
            with _open_zstd_reader(raw_stream) as zstd_stream:
                with tarfile.open(fileobj=zstd_stream, mode="r|") as tf:
                    for member in tf:
                        if not member.isreg():
                            continue
                        safe_name = _safe_member_path(member.name)
                        if safe_name is None:
                            raise ArchivePackageError(f"非法归档成员路径：{member.name}")
                        extracted = tf.extractfile(member)
                        if extracted is None:
                            continue
                        zinfo = zipfile.ZipInfo(
                            filename=safe_name,
                            date_time=_zip_date_time(member.mtime),
                        )
                        zinfo.compress_type = compression
                        zinfo.external_attr = 0o644 << 16
                        with zf.open(zinfo, "w", force_zip64=True) as zip_member:
                            while True:
                                block = extracted.read(chunk_size)
                                if not block:
                                    break
                                zip_member.write(block)
                                yield from sink.drain()
                        yield from sink.drain()
                while zstd_stream.read(chunk_size):
                    pass
        yield from sink.drain()
    finally:
        try:
            raw_stream.close()
        except Exception:
            pass


def _write_archive_stream(
    target: Any,
    *,
    storage: Any,
    normalized: Mapping[str, Any],
    members: list[tuple[str, str, bytes, dict[str, Any] | None]],
    manifest: dict[str, Any],
    progress: Callable[[int], None],
    storage_format: str = _STORAGE_FORMAT_ZIP,
    mtime: int = 0,
) -> tuple[int, int]:
    if storage_format == _STORAGE_FORMAT_TAR_ZST:
        return _write_tar_zst_archive_stream(
            target,
            storage=storage,
            normalized=normalized,
            members=members,
            manifest=manifest,
            progress=progress,
            mtime=mtime,
        )
    original_size = 0
    file_count = 0
    total_files = max(1, len(normalized["files"]))
    manifest["storageFormat"] = _STORAGE_FORMAT_ZIP
    with zipfile.ZipFile(
        target,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        allowZip64=True,
        compresslevel=6,
    ) as zf:
        for member, kind, data, extra in members:
            if kind != "attachment":
                zf.writestr(member, data)
                _append_manifest_member(
                    manifest,
                    member=member,
                    kind=kind,
                    data=data,
                )
                continue
            assert extra is not None
            stream = _open_storage_stream(storage, str(extra["storageId"]))
            actual_size, actual_sha = _write_stream_member(
                zf,
                member,
                stream,
                int(extra["size"]),
                extra.get("sha256"),
            )
            original_size += actual_size
            file_count += 1
            _append_manifest_member(
                manifest,
                member=member,
                kind=kind,
                data=b"",
                extra={
                    **extra,
                    "bytes": actual_size,
                    "sha256": actual_sha,
                    "declaredSha256": extra.get("sha256"),
                },
            )
            _report_progress(progress, 1 + int(98 * file_count / total_files))

        normalized_summary = (
            normalized.get("summary")
            if isinstance(normalized.get("summary"), Mapping)
            else {}
        )
        manifest["summary"] = {
            "fileCount": file_count,
            "originalSize": original_size,
            "rosterCount": int(normalized_summary.get("rosterCount", 0) or 0),
            "submittedStudentCount": int(
                normalized_summary.get("submittedStudentCount", 0) or 0
            ),
        }
        zf.writestr(_MANIFEST_NAME, _json_bytes(manifest))
    return original_size, file_count


def build_verified_archive(
    storage: Any,
    snapshot: Mapping[str, Any],
    attempt_id: str,
    progress: Callable[[int], None],
) -> dict[str, Any]:
    """生成并发布一个严格验证过的作业归档包（默认 .tar.zst 固实压缩，下载时转为 .zip）。

    返回字段：``storage_id``、``filename``、``sha256``、``archive_size``、
    ``original_size``、``file_count``、``manifest``。只有正式存储回读校验成功后才
    返回；任何异常都会抛出 ``ArchivePackageError``，且绝不删除原件。
    """

    callback = _assert_callback(progress)
    normalized = _validate_snapshot(snapshot)
    attempt = _safe_segment(attempt_id, "attempt", limit=120)
    required_bytes = _estimated_archive_bytes(normalized)
    writer_factory = getattr(storage, "open_writer", None)
    _check_capacity(
        storage,
        required_bytes,
        streamed_writer=callable(writer_factory),
    )
    generated_at = _iso_naive(now_cn_naive())
    members, manifest, filename = _archive_members(normalized, generated_at)
    storage_format = _archive_storage_format()
    storage_filename = _storage_object_filename(filename, storage_format)
    storage_content_type = (
        "application/zstd"
        if storage_format == _STORAGE_FORMAT_TAR_ZST
        else "application/zip"
    )
    temp_suffix = ".tar.zst" if storage_format == _STORAGE_FORMAT_TAR_ZST else ".zip"
    mtime = _archive_mtime_seconds(generated_at or "")
    max_archive_bytes = _archive_max_bytes()
    published_id: str | None = None
    temp_path: str | None = None
    try:
        _report_progress(callback, 0)
        if callable(writer_factory):
            sink: _HashingSink | None = None
            with writer_factory(
                storage_filename,
                prefix=f"archives/{attempt}",
                content_type=storage_content_type,
            ) as writer:
                sink = _HashingSink(writer)
                original_size, file_count = _write_archive_stream(
                    sink,
                    storage=storage,
                    normalized=normalized,
                    members=members,
                    manifest=manifest,
                    progress=callback,
                    storage_format=storage_format,
                    mtime=mtime,
                )
                archive_size = sink.bytes_written
                if archive_size > max_archive_bytes:
                    raise ArchivePackageError("实际归档大小超过配置上限")
            storage_id = getattr(writer, "storage_id", None)
            if not storage_id or sink is None:
                raise ArchivePackageError("候选归档包写入正式存储失败")
            published_id = str(storage_id)
            archive_sha256 = sink.digest.hexdigest()
        else:
            fd, temp_path = tempfile.mkstemp(
                prefix="archive-candidate-",
                suffix=temp_suffix,
                dir=_archive_temp_directory(storage),
            )
            os.close(fd)
            with open(temp_path, "w+b") as target:
                original_size, file_count = _write_archive_stream(
                    target,
                    storage=storage,
                    normalized=normalized,
                    members=members,
                    manifest=manifest,
                    progress=callback,
                    storage_format=storage_format,
                    mtime=mtime,
                )
            archive_size = os.path.getsize(temp_path)
            if archive_size > max_archive_bytes:
                raise ArchivePackageError("实际归档大小超过配置上限")
            local_digest = hashlib.sha256()
            with open(temp_path, "rb") as source:
                while True:
                    block = source.read(_CHUNK_SIZE)
                    if not block:
                        break
                    local_digest.update(block)
            archive_sha256 = local_digest.hexdigest()
            _report_progress(callback, 99)
            saver = getattr(storage, "save_file", None)
            if not callable(saver):
                raise ArchivePackageError("存储适配器不支持文件流式保存")
            saved = saver(
                storage_filename,
                temp_path,
                archive_size,
                prefix=f"archives/{attempt}",
            )
            storage_id = getattr(saved, "storage_id", None)
            if not getattr(saved, "ok", False) or not storage_id:
                raise ArchivePackageError("候选归档包写入正式存储失败")
            published_id = str(storage_id)

        if verify_stored_archive(storage, published_id, archive_sha256) is not True:
            raise ArchivePackageError("正式存储归档包回读校验失败")
        _report_progress(callback, 100)
        return {
            "storage_id": published_id,
            "filename": filename,
            "sha256": archive_sha256,
            "archive_size": archive_size,
            "original_size": original_size,
            "file_count": file_count,
            "manifest": manifest,
        }
    except ArchivePackageError:
        if published_id:
            _remove_candidate(storage, published_id)
        raise
    except Exception as exc:
        if published_id:
            _remove_candidate(storage, published_id)
        raise ArchivePackageError("归档包生成或验证失败") from exc
    finally:
        if temp_path:
            try:
                os.remove(temp_path)
            except OSError:
                pass


def _remove_candidate(storage: Any, storage_id: str) -> None:
    """只清理本函数刚发布且验证失败的候选归档对象。"""

    try:
        delete = getattr(storage, "delete", None)
        if callable(delete):
            delete(storage_id)
    except Exception:
        # 发布记录尚未由调用方持久化；后续通用孤儿维护会基于该隔离前缀回收。
        pass
