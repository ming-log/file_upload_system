"""作业提交、下载与导出路由。

上传协议保持兼容：新前端使用重复的 ``files`` 字段，历史调用方仍可使用单数 ``file``。
文件按块读取、计数并计算摘要，校验通过后才写入存储；任何存储或数据库失败都会补偿
删除本次新对象。重交成功只回收不再被当前或其他提交引用的旧对象，清理失败不会回滚
已成功提交。

下载使用受控文件流；课程/作业导出共用一个临时 ZIP 服务，输出状态表、附件、缺失清单
和带字节数/SHA-256 的 manifest，响应结束后删除临时文件。
"""

from __future__ import annotations

import logging
import os
import re
import uuid
from datetime import datetime
from typing import Any, BinaryIO, Iterator, Optional

import anyio
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, field_validator
from starlette.background import BackgroundTask

from app.adapters.email_service import EmailService, SubmissionRecord
from app.adapters.storage_service import StorageService
from app.api.access import (
    require_accessible_submission,
    require_enrolled_assignment,
    require_manage_assignment,
    require_manage_course,
)
from app.api.deps import (
    CurrentUser,
    get_email_service,
    get_repository,
    get_storage_service,
    require_roles,
    to_naive_cn,
    now_provider,
)
from app.api.errors import http_exception_for
from app.api.serializers import serialize_submission
from app.core.clock import CHINA_TZ
from app.core.errors import ErrorCode
from app.repository import Repository
from app.services.submission_export_service import (
    ExportArtifact,
    ExportBuildError,
    SubmissionExportService,
    remove_export_artifact,
)
from app.services.transfer_service import (
    TransferLimits,
    TransferValidationError,
    cleanup_replaced_files,
    cleanup_storage_ids,
    effective_total_bytes,
    get_transfer_limits,
    open_storage_stream,
    remove_temp_dir,
    save_staged_upload,
    stage_uploads,
)

from app.api.routes.resumable_uploads import router as resumable_uploads_router
from app.services.assignment_lock import assignment_write_lock
from app.services.resumable_upload_service import ResumableUploadService
from app.services.submission_download_service import (
    SubmissionDownload,
    SubmissionDownloadError,
    create_download_token,
    ensure_legacy_attachment_available,
    find_submission_attachment,
    resolve_download_token,
)

__all__ = ["router"]

logger = logging.getLogger(__name__)
router = APIRouter(tags=["submissions"])
router.include_router(resumable_uploads_router)


def _safe_download_filename(filename: str) -> str:
    """清理路径分隔符和控制字符，同时保留中文等 Unicode 文件名。"""

    cleaned = str(filename or "download").replace("\\", "_").replace("/", "_")
    cleaned = re.sub(r"[\x00-\x1f\x7f]", "_", cleaned)
    for bad in (":", "*", "?", '"', "<", ">", "|"):
        cleaned = cleaned.replace(bad, "_")
    return cleaned.strip(". ")[:200] or "download"


def _content_disposition(filename: str) -> str:
    from urllib.parse import quote

    safe_name = _safe_download_filename(filename)
    ascii_fallback = safe_name.encode("ascii", "ignore").decode("ascii").strip() or "download"
    ascii_fallback = re.sub(r"[^A-Za-z0-9._() -]", "_", ascii_fallback)[:150].strip() or "download"
    quoted = quote(safe_name, safe="")
    return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quoted}"


def _security_headers() -> dict[str, str]:
    return {
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }


def _download_error_response(
    status_code: int,
    error_code: str,
    message: str,
    *,
    details: Optional[dict[str, Any]] = None,
) -> JSONResponse:
    """GET/HEAD 失败统一返回同源 JSON，绝不带 attachment 响应头。"""

    return JSONResponse(
        status_code=status_code,
        content={
            "detail": {
                "error_code": error_code,
                "message": message,
                "details": details or {},
            }
        },
        headers=_security_headers(),
    )


def _download_exception_response(exc: SubmissionDownloadError) -> JSONResponse:
    return _download_error_response(exc.status_code, exc.code, exc.message)


def _http_exception_response(exc: HTTPException) -> JSONResponse:
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    return _download_error_response(
        exc.status_code,
        str(detail.get("error_code") or "FORBIDDEN"),
        str(detail.get("message") or "无权下载该附件"),
        details=detail.get("details") if isinstance(detail.get("details"), dict) else None,
    )


def _stream_length(stream: BinaryIO) -> Optional[int]:
    """尽力从已打开的流读取可信长度，绝不通过完整读取计算。"""

    try:
        return len(stream)  # type: ignore[arg-type]
    except Exception:
        pass
    getbuffer = getattr(stream, "getbuffer", None)
    if callable(getbuffer):
        try:
            return len(getbuffer())
        except Exception:
            pass
    fileno = getattr(stream, "fileno", None)
    if callable(fileno):
        try:
            return int(os.fstat(fileno()).st_size)
        except Exception:
            pass
    try:
        if stream.seekable():
            position = stream.tell()
            stream.seek(0, os.SEEK_END)
            size = int(stream.tell())
            stream.seek(position, os.SEEK_SET)
            return max(0, size)
    except Exception:
        pass
    return None


def _download_headers(
    download: SubmissionDownload,
    *,
    stream: Optional[BinaryIO] = None,
) -> dict[str, str]:
    headers = _security_headers()
    headers.update(
        {
            "Content-Disposition": _content_disposition(download.filename),
            "Accept-Ranges": "none",
        }
    )
    size = download.expected_size
    if size is None and stream is not None:
        size = _stream_length(stream)
    if isinstance(size, int) and size >= 0:
        headers["Content-Length"] = str(size)
    return headers


def _open_submission_stream(
    storage: StorageService,
    storage_id: str,
    *,
    allow_legacy_load: bool = False,
) -> Optional[BinaryIO]:
    opener = getattr(storage, "open_stream", None)
    if callable(opener):
        stream = opener(storage_id)
        if stream is not None:
            return stream
    # The one-time native-download route must never fall back to reading the
    # complete object into memory.  Only the legacy authenticated GET keeps the
    # historical adapter compatibility path.
    if not allow_legacy_load:
        return None
    loader = getattr(storage, "load", None)
    if not callable(loader):
        return None
    data = loader(storage_id)
    if data is None:
        return None
    import io

    return io.BytesIO(data)


class CreateFileDownloadTokenRequest(BaseModel):
    storageId: str = Field(min_length=1, max_length=1024)

    @field_validator("storageId")
    @classmethod
    def validate_storage_id(cls, value: str) -> str:
        if not value.strip() or value != value.strip():
            raise ValueError("storageId 必须是非空且首尾无空白的字符串")
        return value


def _iter_stream(stream: BinaryIO, chunk_size: int = 1024 * 1024) -> Iterator[bytes]:
    try:
        while True:
            chunk = stream.read(chunk_size)
            if not chunk:
                break
            yield chunk
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _close_stream(stream: BinaryIO) -> None:
    try:
        stream.close()
    except Exception:
        pass


def _iter_artifact(path: str, chunk_size: int = 1024 * 1024) -> Iterator[bytes]:
    try:
        with open(path, "rb") as archive:
            while True:
                chunk = archive.read(chunk_size)
                if not chunk:
                    break
                yield chunk
    finally:
        # 客户端中止时也会走生成器 finally；与响应 BackgroundTask 双重幂等清理。
        remove_export_artifact(path)


def _artifact_response(artifact: ExportArtifact) -> StreamingResponse:
    try:
        size = os.path.getsize(artifact.path)
    except Exception:
        remove_export_artifact(artifact.path)
        raise
    return StreamingResponse(
        _iter_artifact(artifact.path),
        media_type="application/zip",
        headers={
            "Content-Disposition": _content_disposition(artifact.filename),
            "Content-Length": str(size),
        },
        background=BackgroundTask(remove_export_artifact, artifact.path),
    )


def _deadline_error() -> Exception:
    return http_exception_for(ErrorCode.DEADLINE_PASSED)


@router.get("/submissions", summary="提交记录列表")
def list_submissions(
    current: CurrentUser = Depends(require_roles("admin", "teacher", "student")),
    repository: Repository = Depends(get_repository),
) -> list[dict[str, Any]]:
    if current.role == "admin":
        subs = repository.list_submissions()
    elif current.role == "teacher":
        subs = repository.list_submissions(teacher_id=current.user_id)
    else:
        subs = repository.list_submissions(student_id=current.user_id)
    return [serialize_submission(s) for s in subs]


@router.post("/assignments/{assignment_id}/submissions", summary="学生提交作业文件")
async def submit_assignment(
    assignment_id: str,
    background_tasks: BackgroundTasks,
    request: Request,
    files: Optional[list[UploadFile]] = File(default=None, description="作业文件（可多个）"),
    file: Optional[UploadFile] = File(default=None, description="兼容单文件字段名"),
    comment: str = Form(default=""),
    operationId: str = Form(default=""),
    current: CurrentUser = Depends(require_roles("student")),
    repository: Repository = Depends(get_repository),
    storage: StorageService = Depends(get_storage_service),
    email_service: EmailService = Depends(get_email_service),
    now: datetime = Depends(now_provider),
    limits: TransferLimits = Depends(get_transfer_limits),
) -> dict[str, Any]:
    """流式接收并校验学生作业提交。

    ``files`` 是当前前端协议；单数 ``file`` 用于历史兼容。服务端按实际读取的字节数
    二次校验单件/总量，且不会信任客户端 Content-Length 或 UploadFile.size。
    """
    operation_text = operationId if isinstance(operationId, str) else ""
    operation_id = operation_text.strip() or uuid.uuid4().hex
    comment_text = comment if isinstance(comment, str) else ""
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", operation_id):
        raise http_exception_for(
            ErrorCode.MISSING_REQUIRED_FIELD,
            message="幂等操作 ID 只能包含字母、数字和 ._:-",
            details={"field": "operationId"},
        )
    uploads = list(files or [])
    if file is not None:
        uploads.append(file)

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > limits.request_bytes:
                raise http_exception_for(
                    ErrorCode.FILE_TOO_LARGE,
                    message=(
                        "请求体超过 "
                        f"{limits.request_bytes // (1024 * 1024)} MiB 代理边界"
                    ),
                    details={
                        "kind": "request_size",
                        "limit": limits.request_bytes,
                    },
                )
        except ValueError:
            pass

    assignment, course, _clazz = require_enrolled_assignment(
        repository, current, assignment_id
    )
    student = repository.get_user(current.user_id)
    if student is None or student.role != "student":
        raise http_exception_for(ErrorCode.FORBIDDEN)

    if len(comment_text) > limits.max_comment_chars:
        raise http_exception_for(
            ErrorCode.FIELD_TOO_LONG,
            message=f"备注最多 {limits.max_comment_chars} 个字符",
            details={"field": "comment", "limit": limits.max_comment_chars},
        )

    # multipart 在进入路由前已完整接收；这里只使用一次依赖时钟作为服务器完整接收
    # 时间、截止判定和 submitted_at，后续慢存储耗时不得改变该业务时刻。
    submitted_at = to_naive_cn(now)
    if submitted_at > assignment.deadline:
        raise _deadline_error()

    total_limit = effective_total_bytes(limits, assignment.max_file_size_mb)
    max_file_bytes = int(assignment.max_file_size_mb) * 1024 * 1024
    temp_dir: Optional[str] = None
    saved_ids: list[str] = []
    saved_files: list[dict[str, Any]] = []
    old_files: list[dict[str, Any]] = []
    payload: dict[str, Any]
    committed = False
    database_failed = False
    duplicate_operation = False
    lock_handle = None

    try:
        try:
            staged, temp_dir = await stage_uploads(
                uploads,
                allowed_extensions=list(assignment.allowed_extensions),
                max_file_bytes=max_file_bytes,
                limits=limits,
                total_limit_bytes=total_limit,
            )
        except TransferValidationError as exc:
            raise http_exception_for(
                exc.error_code,
                message=exc.message,
                details=exc.details,
            ) from exc

        course_label = course.name
        student_label = student.student_id or student.account
        if student.name:
            student_label = f"{student_label}_{student.name}"
        storage_prefix = f"{course_label}/{assignment.title}/{student_label}"

        for staged_file in staged:
            # 屏蔽客户端取消直到存储返回：否则线程内可能已落盘，而请求来不及登记
            # storageId 做补偿。取消会在离开保护块后统一触发外层清理。
            with anyio.CancelScope(shield=True):
                try:
                    result = await save_staged_upload(
                        storage,
                        staged_file,
                        prefix=storage_prefix,
                        timeout_seconds=limits.storage_timeout_seconds,
                    )
                except Exception as exc:
                    logger.error(
                        "存储适配器抛出未分类异常：operation=%s reason=%s",
                        operation_id,
                        type(exc).__name__,
                    )
                    raise http_exception_for(ErrorCode.STORAGE_FAILED) from exc
            if not result.ok:
                assert result.error_code is not None
                raise http_exception_for(result.error_code)
            assert result.storage_id is not None
            saved_ids.append(result.storage_id)
            _, ext = os.path.splitext(staged_file.filename)
            saved_files.append(
                {
                    "name": staged_file.filename,
                    "size": staged_file.size,
                    "type": ext.lower(),
                    "storageId": result.storage_id,
                    "sha256": staged_file.sha256,
                    "operationId": operation_id,
                }
            )

        try:
            # 同一学生/作业的 multipart 完成也串行化，客户端重复 operationId
            # 只返回第一次回执；第二次上传的新对象只做补偿清理。
            resume_service = ResumableUploadService(limits)
            lock_handle = await anyio.to_thread.run_sync(
                resume_service.acquire_finalize_lock, student.id, assignment_id
            )
            with assignment_write_lock(repository, assignment_id) as locked_assignment:
                # Serialize the final write with the archiver's assignment-row
                # lock. The deadline and archive check must happen after the
                # lock, not from the pre-upload read above.
                if submitted_at > locked_assignment.deadline:
                    raise _deadline_error()
                if repository.archive_exists_for_assignment(assignment_id):
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "error_code": "ASSIGNMENT_ARCHIVE_LOCKED",
                            "message": "该作业已进入归档流程，不能继续覆盖提交",
                            "details": {},
                        },
                    )
                existing = repository.get_submission_for(student.id, assignment_id)
                old_files = list(existing.files or []) if existing is not None else []
                existing_operation = None
                if existing is not None and existing.files:
                    existing_operation = next(
                        (
                            item.get("operationId")
                            for item in existing.files
                            if isinstance(item, dict) and item.get("operationId")
                        ),
                        None,
                    )
                if existing is not None and existing_operation == operation_id:
                    expected = [
                        (item["name"], item["size"], item.get("sha256"))
                        for item in (existing.files or [])
                    ]
                    current_items = [
                        (item["name"], item["size"], item.get("sha256"))
                        for item in saved_files
                    ]
                    if expected != current_items or existing.comment != comment_text:
                        raise HTTPException(
                            status_code=409,
                            detail={
                                "error_code": "IDEMPOTENCY_CONFLICT",
                                "message": "同一幂等操作 ID 不能用于不同文件或备注",
                                "details": {"field": "operationId"},
                            },
                        )
                    submission = existing
                    duplicate_operation = True
                else:
                    submission = repository.upsert_submission(
                        student_id=student.id,
                        assignment_id=assignment_id,
                        files=saved_files,
                        comment=comment_text,
                        submitted_at=submitted_at,
                    )
                payload = serialize_submission(submission)
            committed = True
        except BaseException:
            database_failed = True
            raise
        finally:
            if lock_handle is not None:
                await anyio.to_thread.run_sync(
                    resume_service.release_finalize_lock, lock_handle
                )
                lock_handle = None

        if duplicate_operation:
            failed_cleanup = await cleanup_storage_ids(storage, saved_ids)
            if failed_cleanup:
                logger.warning(
                    "幂等重复提交的新对象补偿清理未完成：operation=%s failed=%s",
                    operation_id,
                    len(failed_cleanup),
                )
            saved_ids.clear()
            payload["file_name"] = ", ".join(
                str(item.get("name", "")) for item in (submission.files or [])
            )
            payload["totalSize"] = sum(
                int(item.get("size", 0) or 0) for item in (submission.files or [])
            )
            payload["operationId"] = operation_id
            payload["duplicate"] = True
        else:
            payload["file_name"] = ", ".join(item["name"] for item in saved_files)
            payload["totalSize"] = sum(item["size"] for item in saved_files)
            payload["operationId"] = operation_id

            # 提交已落库；旧对象回收失败只形成可观察的部分成功状态。
            cleanup = await cleanup_replaced_files(
                repository,
                storage,
                old_files,
                set(saved_ids),
            )
            payload["cleanup"] = cleanup.as_dict()
            if not cleanup.ok:
                logger.warning(
                    "提交成功但旧对象清理失败：operation=%s targets=%s failures=%s",
                    operation_id,
                    cleanup.attempted,
                    len(cleanup.failed),
                )
    except BaseException:
        # 所有失败/取消共用唯一补偿路径，避免数据库异常时重复删除同一批新对象。
        if not committed and saved_ids:
            with anyio.CancelScope(shield=True):
                failed_ids = await cleanup_storage_ids(storage, saved_ids)
            if failed_ids:
                logger.error(
                    "提交失败补偿未完全清理：operation=%s database=%s failed=%s",
                    operation_id,
                    database_failed,
                    len(failed_ids),
                )
            elif database_failed:
                logger.error(
                    "提交数据库写入失败，已完成新对象补偿：operation=%s objects=%s",
                    operation_id,
                    len(saved_ids),
                )
        elif committed:
            logger.warning("提交已落库但响应收尾中断：operation=%s", operation_id)
        raise
    finally:
        # 取消请求同样必须释放 multipart 暂存目录。
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(remove_temp_dir, temp_dir)

    if not duplicate_operation:
        record = SubmissionRecord(
            submission_id=payload["id"],
            assignment_title=assignment.title,
            submitted_at=submitted_at,
            file_name=payload["file_name"],
        )
        background_tasks.add_task(email_service.notify_submission, record, student.email)
    return payload


@router.post(
    "/submissions/{submission_id}/file/download-token",
    summary="申请单个作业附件的一次性短时下载链接",
)
def create_file_download_token(
    submission_id: str,
    payload: CreateFileDownloadTokenRequest,
    current: CurrentUser = Depends(require_roles("admin", "teacher", "student")),
    repository: Repository = Depends(get_repository),
    now: datetime = Depends(now_provider),
) -> JSONResponse:
    try:
        raw_token, expires_at = create_download_token(
            repository,
            current,
            submission_id,
            payload.storageId,
            now=now,
        )
    except SubmissionDownloadError as exc:
        return _download_exception_response(exc)
    except HTTPException as exc:
        return _http_exception_response(exc)
    response = JSONResponse(
        {
            "url": f"/api/submission-downloads/{raw_token}",
            "expiresAt": expires_at.replace(tzinfo=CHINA_TZ).isoformat(timespec="seconds"),
        }
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.head(
    "/submission-downloads/{token}",
    summary="探测一次性附件下载响应头（不核销）",
)
def inspect_submission_download(
    token: str,
    repository: Repository = Depends(get_repository),
    now: datetime = Depends(now_provider),
) -> Response:
    try:
        download = resolve_download_token(
            repository, token, now=now, consume=False
        )
    except SubmissionDownloadError as exc:
        return _download_exception_response(exc)
    except HTTPException as exc:
        return _http_exception_response(exc)
    return Response(
        status_code=200,
        media_type="application/octet-stream",
        headers=_download_headers(download),
    )


@router.get(
    "/submission-downloads/{token}",
    summary="凭一次性短时链接流式下载单个作业附件",
)
def download_submission_by_token(
    token: str,
    repository: Repository = Depends(get_repository),
    storage: StorageService = Depends(get_storage_service),
    now: datetime = Depends(now_provider),
) -> Response:
    try:
        download = resolve_download_token(repository, token, now=now)
    except SubmissionDownloadError as exc:
        return _download_exception_response(exc)
    except HTTPException as exc:
        return _http_exception_response(exc)

    # resolve_download_token committed (or rolled back for HEAD) before returning;
    # no database connection remains checked out while the stream is consumed.
    try:
        stream = _open_submission_stream(storage, download.storage_id)
    except Exception as exc:
        logger.warning("一次性附件流打开失败：kind=%s", type(exc).__name__)
        stream = None
    if stream is None:
        return _download_error_response(
            502, "STORAGE_FAILED", "文件不存在或暂时无法读取"
        )
    return StreamingResponse(
        _iter_stream(stream),
        media_type="application/octet-stream",
        headers=_download_headers(download, stream=stream),
        background=BackgroundTask(_close_stream, stream),
    )


@router.get("/submissions/{submission_id}/file", summary="流式下载提交文件")
def download_submission_file(
    submission_id: str,
    storageId: str,
    current: CurrentUser = Depends(require_roles("admin", "teacher", "student")),
    repository: Repository = Depends(get_repository),
    storage: StorageService = Depends(get_storage_service),
) -> StreamingResponse:
    """逐块返回单个提交附件；学生仅能读取自己的提交。"""
    submission = require_accessible_submission(repository, current, submission_id)
    try:
        ensure_legacy_attachment_available(repository, submission)
    except SubmissionDownloadError as exc:
        return _download_exception_response(exc)
    meta = find_submission_attachment(submission, storageId)
    if meta is None:
        raise http_exception_for(ErrorCode.STORAGE_FAILED, message="文件不可用")

    # 该路由是同步函数，FastAPI 已在线程池中执行；这里仍保留统一的流式读取语义。
    try:
        stream = _open_submission_stream(
            storage, storageId, allow_legacy_load=True
        )
    except Exception as exc:
        logger.warning("旧版附件流打开失败：kind=%s", type(exc).__name__)
        stream = None
    if stream is None:
        raise http_exception_for(ErrorCode.STORAGE_FAILED, message="文件不存在")

    filename = str(meta.get("name") or "download")
    expected_size = meta.get("size")
    headers = _security_headers()
    headers.update(
        {
            "Content-Disposition": _content_disposition(filename),
            "Accept-Ranges": "none",
        }
    )
    if (
        isinstance(expected_size, int)
        and not isinstance(expected_size, bool)
        and expected_size >= 0
    ):
        headers["Content-Length"] = str(expected_size)
    else:
        inferred_size = _stream_length(stream)
        if inferred_size is not None:
            headers["Content-Length"] = str(inferred_size)
    return StreamingResponse(
        _iter_stream(stream),
        media_type="application/octet-stream",
        headers=headers,
        background=BackgroundTask(_close_stream, stream),
    )


@router.get(
    "/courses/{course_id}/submissions/export",
    summary="导出课程全部提交（临时 ZIP）",
)
def export_course_submissions(
    course_id: str,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
    storage: StorageService = Depends(get_storage_service),
    limits: TransferLimits = Depends(get_transfer_limits),
) -> StreamingResponse:
    course = require_manage_course(repository, current, course_id)
    try:
        artifact = SubmissionExportService(limits).build_course(repository, storage, course)
    except ExportBuildError as exc:
        raise http_exception_for(exc.error_code, message=exc.message) from exc
    return _artifact_response(artifact)


@router.get(
    "/assignments/{assignment_id}/submissions/export",
    summary="导出作业全部提交（临时 ZIP）",
)
def export_assignment_submissions(
    assignment_id: str,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
    storage: StorageService = Depends(get_storage_service),
    limits: TransferLimits = Depends(get_transfer_limits),
    now: datetime = Depends(now_provider),
) -> StreamingResponse:
    assignment = require_manage_assignment(repository, current, assignment_id)
    if (
        repository.published_archive_for_assignment(assignment_id) is not None
        or to_naive_cn(now) >= assignment.deadline
    ):
        raise HTTPException(
            status_code=410,
            detail={
                "error_code": "ASSIGNMENT_ARCHIVED",
                "message": "作业已截止或已归档，旧附件导出入口已关闭，请下载正式归档包",
                "details": {},
            },
        )
    course = repository.get_course(assignment.course_id)
    if course is None:
        raise http_exception_for(ErrorCode.COURSE_NOT_FOUND)
    clazz = repository.get_class(course.class_id)
    try:
        artifact = SubmissionExportService(limits).build_assignment(
            repository, storage, assignment, course, clazz
        )
    except ExportBuildError as exc:
        raise http_exception_for(exc.error_code, message=exc.message) from exc
    return _artifact_response(artifact)
