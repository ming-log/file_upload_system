"""提交文件传输的基础设施。

本模块只承载与路由无关、可独立测试的传输逻辑：

* 可配置的文件数量、整单字节数、分块大小、存储超时与导出预算；
* 将上传流按块落到请求级临时目录，同时在流式读取过程中计算字节数与 SHA-256；
* 在存储成功但数据库失败时补偿删除本次新对象；
* 重交成功后仅回收不再被任何提交引用的旧对象，并把清理失败显式报告给调用方。

上传文件不会整体读入内存。``UploadFile.read`` 的分块读取由 Starlette 在线程池中执行，
临时文件写入与存储调用通过 ``anyio.to_thread.run_sync`` 离开事件循环。存储适配器自身
还使用固定大小的有界执行器，因此存储故障时不会为每个请求创建线程。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, BinaryIO, Optional

import anyio
from fastapi import UploadFile
from sqlalchemy import String, cast, func, or_, select

from app.adapters.storage_service import StorageResult, StorageService
from app.core.errors import ErrorCode
from app.models import Submission

__all__ = [
    "CleanupReport",
    "StagedUpload",
    "TransferLimits",
    "TransferValidationError",
    "cleanup_replaced_files",
    "cleanup_storage_ids",
    "effective_total_bytes",
    "get_transfer_limits",
    "open_storage_stream",
    "stage_uploads",
]

MiB = 1024 * 1024
# 一次只把少量旧对象键放进 SQL，避免超大 IN 列表和一次性加载引用表。
_REFERENCE_QUERY_BATCH_SIZE = 25


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw.strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, value)


def _env_float(name: str, default: float, *, minimum: float = 0.001) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = float(raw.strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, value)


@dataclass(frozen=True)
class TransferLimits:
    """上传与导出的运行配置（均为进程级配置，可由环境变量覆盖）。

    历史兼容规则：整单业务上限至少放宽到当前作业的单件上限，但绝不会超过
    ``request_bytes`` 这个代理边界。默认保持 Nginx 的 600 MiB 请求上限，业务整单
    使用 550 MiB，为 multipart 头和协议开销预留空间。
    """

    max_files: int = 10
    total_bytes: int = 550 * MiB
    request_bytes: int = 600 * MiB
    chunk_size: int = MiB
    max_comment_chars: int = 5000
    storage_timeout_seconds: float = 30.0
    upload_temp_dir: Optional[str] = None

    # 断点续传只使用同一共享暂存目录下的独立元数据库和分片目录；旧库未迁移时
    # 仍可启动，扩展结构在首次访问断点接口时创建。
    resumable_chunk_bytes: int = 4 * MiB
    resumable_max_chunks: int = 10000
    resumable_ttl_seconds: int = 24 * 60 * 60

    export_temp_dir: Optional[str] = None
    export_max_bytes: int = 1024 * MiB
    export_timeout_seconds: float = 1800.0
    export_chunk_size: int = MiB

    @classmethod
    def from_env(cls) -> "TransferLimits":
        return cls(
            max_files=_env_int("SUBMISSION_MAX_FILES", 10),
            total_bytes=_env_int("SUBMISSION_MAX_TOTAL_MB", 550) * MiB,
            request_bytes=_env_int("SUBMISSION_MAX_REQUEST_MB", 600) * MiB,
            chunk_size=_env_int("SUBMISSION_CHUNK_SIZE_MB", 1) * MiB,
            max_comment_chars=_env_int("SUBMISSION_COMMENT_MAX_CHARS", 5000),
            storage_timeout_seconds=_env_float("STORAGE_TIMEOUT_SECONDS", 30.0),
            upload_temp_dir=os.getenv("UPLOAD_TEMP_DIR") or None,
            resumable_chunk_bytes=_env_int("SUBMISSION_RESUME_CHUNK_MB", 4) * MiB,
            resumable_max_chunks=_env_int("SUBMISSION_RESUME_MAX_CHUNKS", 10000),
            resumable_ttl_seconds=_env_int(
                "SUBMISSION_RESUME_TTL_SECONDS", 24 * 60 * 60
            ),
            export_temp_dir=os.getenv("EXPORT_TEMP_DIR") or None,
            export_max_bytes=_env_int("EXPORT_MAX_MB", 1024) * MiB,
            export_timeout_seconds=_env_float("EXPORT_TIMEOUT_SECONDS", 1800.0),
            export_chunk_size=_env_int("EXPORT_CHUNK_SIZE_MB", 1) * MiB,
        )


@lru_cache(maxsize=1)
def get_transfer_limits() -> TransferLimits:
    """返回缓存后的进程级传输配置（测试可通过 FastAPI 依赖覆盖）。"""
    return TransferLimits.from_env()


def effective_total_bytes(
    limits: TransferLimits, assignment_max_file_size_mb: int
) -> int:
    """计算本次上传的实际整单上限。

    默认 550 MiB；若历史作业的单件上限更大，则至少放到该单件上限，避免升级后
    旧作业无法提交。但仍以请求边界（默认 600 MiB）为硬上限。
    """
    per_file = max(0, int(assignment_max_file_size_mb)) * MiB
    return min(limits.request_bytes, max(limits.total_bytes, per_file))


class TransferValidationError(Exception):
    """可在 API 层稳定映射成业务错误码的传输校验异常。"""

    def __init__(
        self,
        error_code: ErrorCode,
        message: str,
        *,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.details = details or {}


@dataclass(frozen=True)
class StagedUpload:
    """已在请求级临时目录完成校验的文件。"""

    filename: str
    path: Path
    size: int
    sha256: str
    content_type: str
    chunks: int
    declared_size: Optional[int] = None


@dataclass
class CleanupReport:
    """旧对象回收结果；失败不会把已经成功的提交回滚。"""

    attempted: int = 0
    deleted: int = 0
    kept_referenced: int = 0
    retry_queued: int = 0
    failed: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failed

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": "completed" if self.ok else "partial" if self.deleted else "failed",
            "attempted": self.attempted,
            "deleted": self.deleted,
            "keptReferenced": self.kept_referenced,
            "retryQueued": self.retry_queued,
            "failedCount": len(self.failed),
        }


def _safe_filename(value: str) -> str:
    name = (value or "file").replace("\\", "/").rsplit("/", 1)[-1].strip()
    for bad in ("\x00", "\r", "\n", ":", "*", "?", '"', "<", ">", "|"):
        name = name.replace(bad, "_")
    return name.strip(". ") or "file"


def _extension_allowed(filename: str, allowed: Sequence[str]) -> bool:
    if "*" in allowed:
        return True
    normalized = {
        token if str(token).startswith(".") else f".{token}"
        for token in allowed
        if str(token).strip()
    }
    return Path(filename).suffix.lower() in {token.lower() for token in normalized}


def _make_temp_dir(parent: Optional[str], prefix: str) -> str:
    if parent:
        Path(parent).mkdir(parents=True, exist_ok=True)
    return tempfile.mkdtemp(prefix=prefix, dir=parent)


def _open_write(path: Path) -> BinaryIO:
    # 仅请求进程可读写；dup 给存储适配器时只需读取。
    return path.open("wb")


async def stage_uploads(
    uploads: Sequence[UploadFile],
    *,
    allowed_extensions: Sequence[str],
    max_file_bytes: int,
    limits: TransferLimits,
    total_limit_bytes: int,
) -> tuple[list[StagedUpload], str]:
    """按块落盘并校验上传文件。

    返回 ``(已暂存文件, 请求临时目录)``。调用方必须在请求结束时删除临时目录。
    校验顺序为元数据/数量/声明长度 → 实际分块计数 → 内容摘要，最终以实际读到的
    字节数为准，不能信任浏览器声明的 ``UploadFile.size``。
    """
    if not uploads:
        raise TransferValidationError(ErrorCode.EMPTY_FILE, "请至少选择一个文件")
    if len(uploads) > limits.max_files:
        raise TransferValidationError(
            ErrorCode.BATCH_LIMIT_EXCEEDED,
            f"一次最多提交 {limits.max_files} 个文件",
            details={"kind": "file_count", "limit": limits.max_files},
        )

    # 先做全量元数据预检，尽量避免读到一半才因后续文件明显不合规而浪费带宽。
    declared_total = 0
    declared_complete = True
    for upload in uploads:
        filename = _safe_filename(upload.filename or "file")
        if not _extension_allowed(filename, allowed_extensions):
            raise TransferValidationError(
                ErrorCode.EXTENSION_NOT_ALLOWED,
                "文件扩展名不被允许",
                details={"fileName": filename, "allowed": list(allowed_extensions)},
            )
        declared = getattr(upload, "size", None)
        if isinstance(declared, int) and declared >= 0:
            declared_total += declared
            if declared > max_file_bytes:
                raise TransferValidationError(
                    ErrorCode.FILE_TOO_LARGE,
                    "文件超过单件大小限制",
                    details={"fileName": filename, "limit": max_file_bytes},
                )
            if declared > total_limit_bytes:
                raise TransferValidationError(
                    ErrorCode.FILE_TOO_LARGE,
                    "本次提交总大小超过限制",
                    details={"limit": total_limit_bytes, "kind": "total_size"},
                )
        else:
            declared_complete = False
    if declared_complete and declared_total > total_limit_bytes:
        raise TransferValidationError(
            ErrorCode.FILE_TOO_LARGE,
            "本次提交总大小超过限制",
            details={"limit": total_limit_bytes, "kind": "total_size"},
        )

    temp_dir = await anyio.to_thread.run_sync(
        _make_temp_dir, limits.upload_temp_dir, "submission-upload-"
    )
    staged: list[StagedUpload] = []
    total_size = 0
    try:
        for index, upload in enumerate(uploads):
            filename = _safe_filename(upload.filename or f"file-{index + 1}")
            path = Path(temp_dir) / f"{index:03d}-{uuid.uuid4().hex}.part"
            digest = hashlib.sha256()
            file_size = 0
            chunk_count = 0
            handle = await anyio.to_thread.run_sync(_open_write, path)
            try:
                while True:
                    chunk = await upload.read(limits.chunk_size)
                    if not chunk:
                        break
                    file_size += len(chunk)
                    total_size += len(chunk)
                    chunk_count += 1
                    if file_size > max_file_bytes:
                        raise TransferValidationError(
                            ErrorCode.FILE_TOO_LARGE,
                            "文件超过单件大小限制",
                            details={"fileName": filename, "limit": max_file_bytes},
                        )
                    if total_size > total_limit_bytes:
                        raise TransferValidationError(
                            ErrorCode.FILE_TOO_LARGE,
                            "本次提交总大小超过限制",
                            details={
                                "limit": total_limit_bytes,
                                "kind": "total_size",
                            },
                        )
                    digest.update(chunk)
                    await anyio.to_thread.run_sync(handle.write, chunk)
                await anyio.to_thread.run_sync(handle.flush)
                await anyio.to_thread.run_sync(os.fsync, handle.fileno())
            finally:
                # 客户端中止也会抛 CancelledError；关闭句柄属于必须完成的最小清理。
                with anyio.CancelScope(shield=True):
                    await anyio.to_thread.run_sync(handle.close)

            if file_size <= 0:
                raise TransferValidationError(
                    ErrorCode.EMPTY_FILE,
                    "文件为空",
                    details={"fileName": filename},
                )
            declared = getattr(upload, "size", None)
            staged.append(
                StagedUpload(
                    filename=filename,
                    path=path,
                    size=file_size,
                    sha256=digest.hexdigest(),
                    content_type=upload.content_type or "application/octet-stream",
                    chunks=chunk_count,
                    declared_size=declared if isinstance(declared, int) else None,
                )
            )
        return staged, temp_dir
    except BaseException:
        # 中止时普通 await 会立即再次取消；屏蔽取消以释放所有请求级临时文件。
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(shutil.rmtree, temp_dir, True)
        raise


def remove_temp_dir(path: Optional[str]) -> None:
    """幂等删除请求临时目录；供路由的 ``finally`` 调用。"""
    if not path:
        return
    shutil.rmtree(path, ignore_errors=True)


async def save_staged_upload(
    storage: StorageService,
    staged: StagedUpload,
    *,
    prefix: str,
    timeout_seconds: float,
) -> StorageResult:
    """将已完成校验的临时文件交给存储适配器（阻塞调用离开事件循环）。"""
    saver = getattr(storage, "save_file", None)
    if callable(saver):
        return await anyio.to_thread.run_sync(
            lambda: saver(
                staged.filename,
                str(staged.path),
                staged.size,
                timeout_seconds=timeout_seconds,
                prefix=prefix,
            )
        )

    # 兼容历史测试替身/第三方注入对象：保留原有 save(object_name, data) 协议。
    data = await anyio.to_thread.run_sync(staged.path.read_bytes)
    return await anyio.to_thread.run_sync(
        lambda: storage.save(
            staged.filename,
            data,
            timeout_seconds=timeout_seconds,
            prefix=prefix,
        )
    )


async def open_storage_stream(
    storage: StorageService, storage_id: str
) -> Optional[BinaryIO]:
    """在事件循环外打开单文件流；缺件返回 ``None``。"""
    opener = getattr(storage, "open_stream", None)
    if callable(opener):
        return await anyio.to_thread.run_sync(lambda: opener(storage_id))
    loader = getattr(storage, "load", None)
    if not callable(loader):
        return None
    data = await anyio.to_thread.run_sync(lambda: loader(storage_id))
    if data is None:
        return None
    import io

    return io.BytesIO(data)


def _delete_result_ok(result: Any) -> bool:
    # 历史实现返回 None；未抛异常即视为完成。新实现明确返回 bool。
    return result is not False


async def cleanup_storage_ids(
    storage: StorageService,
    storage_ids: Iterable[str],
    *,
    reason: str = "storage-delete-failed",
) -> list[str]:
    """尽力删除给定对象，返回删除失败的 storageId 列表。

    删除失败的系统对象会写入独立维护状态库，供后续重试；状态库不可用时只记录
    不含路径和凭据的告警，不改变当前提交或响应结果。
    """
    failed: list[str] = []
    remover = getattr(storage, "delete", None)
    if not callable(remover):
        failed = list(dict.fromkeys(filter(None, storage_ids)))
    else:
        for storage_id in dict.fromkeys(filter(None, storage_ids)):
            try:
                result = await anyio.to_thread.run_sync(lambda sid=storage_id: remover(sid))
                if not _delete_result_ok(result):
                    failed.append(storage_id)
            except Exception:
                failed.append(storage_id)
    if failed:
        try:
            from app.services.maintenance_service import record_cleanup_failures

            await anyio.to_thread.run_sync(
                lambda: record_cleanup_failures(failed, reason=reason)
            )
        except Exception as exc:
            logger.warning(
                "清理重试任务写入独立状态库失败：failed=%s reason=%s",
                len(failed),
                type(exc).__name__,
            )
    return failed


def _ids_from_files(
    files: object, requested: set[str], found: set[str]
) -> None:
    if not isinstance(files, list):
        return
    for meta in files:
        if not isinstance(meta, Mapping):
            continue
        storage_id = meta.get("storageId")
        if storage_id and str(storage_id) in requested:
            found.add(str(storage_id))


def _like_patterns(storage_id: str) -> set[str]:
    """为通用数据库生成保守的 JSON 文本候选条件。

    SQLite 走精确的 ``json_each`` 分支；其他数据库不支持统一 JSON 表函数时，
    使用原值及常见 JSON 转义形式做 SQL 预过滤，再在 Python 中按 storageId 精确
    匹配。预过滤只会多取候选，不会把“未命中”当作可删除依据之外的风险：查询失败
    时上层会保留全部旧对象。
    """
    return {
        storage_id,
        storage_id.replace("/", "\\/"),
        json.dumps(storage_id, ensure_ascii=False)[1:-1],
        json.dumps(storage_id, ensure_ascii=True)[1:-1],
    }


def _referenced_storage_ids(
    repository: Any, storage_ids: Iterable[str]
) -> set[str]:
    """分批在 SQL 层查询仍引用旧对象的提交，避免 ORM 全表加载。

    SQLite 使用 ``json_each`` + ``json_extract`` 精确筛选候选行；其他方言使用
    ``CAST(files AS text) LIKE`` 做保守预过滤，最终仍以 Python 精确比较 storageId。
    所有批次成功才返回结果；任一 SQL 失败由调用方按“引用状态未知”保守保留旧对象。
    """
    requested = set(dict.fromkeys(filter(None, storage_ids)))
    if not requested:
        return set()
    found: set[str] = set()
    session = repository.session
    ordered = list(requested)
    dialect = session.get_bind().dialect.name

    for start in range(0, len(ordered), _REFERENCE_QUERY_BATCH_SIZE):
        batch = ordered[start : start + _REFERENCE_QUERY_BATCH_SIZE]
        batch_set = set(batch)
        if dialect == "sqlite":
            entries = (
                func.json_each(Submission.files)
                .table_valued("key", "value", "type")
                .alias("file_entry")
            )
            storage_id_expr = func.json_extract(entries.c.value, "$.storageId")
            stmt = select(Submission.files).where(
                select(1)
                .select_from(entries)
                .where(storage_id_expr.in_(batch))
                .exists()
            )
            for files in session.execute(stmt).scalars().all():
                _ids_from_files(files, batch_set, found)
            continue

        predicates = []
        for storage_id in batch:
            for pattern in _like_patterns(storage_id):
                predicates.append(cast(Submission.files, String).contains(pattern))
        stmt = select(Submission.id, Submission.files).where(or_(*predicates))
        for _submission_id, files in session.execute(stmt).all():
            _ids_from_files(files, batch_set, found)
    return found


async def cleanup_replaced_files(
    repository: Any,
    storage: StorageService,
    old_files: Sequence[Mapping[str, Any]],
    new_storage_ids: set[str],
) -> CleanupReport:
    """重交成功后回收旧对象，但严格排除当前及任何其他提交仍引用的对象。

    引用查询或单个删除失败时均保留对象，不冒险造成既有数据丢失。调用方可以把
    ``report.as_dict()`` 原样放入成功响应，让前端/运维看到“提交已成功、旧对象稍后
    需清理”的部分成功状态。
    """
    report = CleanupReport()
    old_ids = list(
        dict.fromkeys(
            str(meta.get("storageId"))
            for meta in old_files
            if isinstance(meta, Mapping) and meta.get("storageId")
        )
    )
    if not old_ids:
        return report

    try:
        referenced = await anyio.to_thread.run_sync(
            _referenced_storage_ids, repository, old_ids
        )
    except Exception:
        report.attempted = len(old_ids)
        report.failed.extend(old_ids)
        try:
            from app.services.maintenance_service import record_cleanup_failures

            report.retry_queued = await anyio.to_thread.run_sync(
                lambda: record_cleanup_failures(
                    report.failed, reason="replaced-submission-reference-check-failed"
                )
            )
        except Exception as exc:
            logger.warning(
                "重交旧对象引用复核失败的清理任务登记失败：failed=%s reason=%s",
                len(report.failed),
                type(exc).__name__,
            )
        return report

    targets = [
        storage_id
        for storage_id in old_ids
        if storage_id not in new_storage_ids and storage_id not in referenced
    ]
    report.kept_referenced = len(old_ids) - len(targets)
    report.attempted = len(targets)
    report.failed = await cleanup_storage_ids(storage, targets)
    report.deleted = len(targets) - len(report.failed)
    if report.failed:
        try:
            from app.services.maintenance_service import record_cleanup_failures

            report.retry_queued = await anyio.to_thread.run_sync(
                lambda: record_cleanup_failures(
                    report.failed, reason="replaced-submission-cleanup"
                )
            )
        except Exception as exc:
            logger.warning(
                "重交旧对象清理任务登记失败：failed=%s reason=%s",
                len(report.failed),
                type(exc).__name__,
            )
    return report
