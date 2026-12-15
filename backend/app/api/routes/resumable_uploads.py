"""学生多文件断点续传 API。

传统 multipart 路由保持原样；本模块提供独立的分片协议，并在完成时复用现有
存储、提交 UPSERT、失败补偿、旧文件回收和邮件通知流程。所有路径均要求学生
认证，且每次会话读取/完成都会重新核对作业所属班级。
"""

from __future__ import annotations

import logging
import os
import re
import shutil
from datetime import datetime
from typing import Any, Optional

import anyio
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.adapters.email_service import EmailService, SubmissionRecord
from app.adapters.storage_service import StorageService
from app.api.access import require_enrolled_assignment
from app.api.deps import (
    CurrentUser,
    get_email_service,
    get_repository,
    get_storage_service,
    now_provider,
    require_roles,
    to_naive_cn,
)
from app.api.errors import http_exception_for
from app.api.serializers import serialize_submission
from app.core.errors import ErrorCode
from app.models import Submission
from app.repository import Repository
from app.services.assignment_lock import assignment_write_lock
from app.services.resumable_upload_service import (
    ResumableError,
    ResumableFileInput,
    ResumableUploadService,
)
from app.services.transfer_service import (
    StagedUpload,
    TransferLimits,
    cleanup_replaced_files,
    cleanup_storage_ids,
    effective_total_bytes,
    get_transfer_limits,
    save_staged_upload,
)

__all__ = ["router", "get_resumable_upload_service"]

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/submissions/resumable", tags=["resumable-uploads"])

_OPERATION_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class ResumableFileSpec(BaseModel):
    clientId: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=255)
    size: int = Field(gt=0)
    lastModified: int = Field(default=0, ge=0)
    type: str = Field(default="application/octet-stream", max_length=255)
    sha256: str = Field(min_length=64, max_length=64)


class CreateResumableUploadRequest(BaseModel):
    assignmentId: str = Field(min_length=1, max_length=64)
    operationId: str = Field(min_length=1, max_length=128)
    files: list[ResumableFileSpec] = Field(min_length=1)


class CompleteResumableUploadRequest(BaseModel):
    comment: str = Field(default="", max_length=100_000)


def get_resumable_upload_service(
    limits: TransferLimits = Depends(get_transfer_limits),
) -> ResumableUploadService:
    """按请求构造轻量服务；目录和扩展表在首次调用时才创建。"""
    return ResumableUploadService(limits)


def _raise_custom(exc: ResumableError) -> None:
    from fastapi import HTTPException

    raise HTTPException(
        status_code=exc.status_code,
        detail={
            "error_code": exc.error_code,
            "message": exc.message,
            "details": exc.details,
        },
    )


def _load_authorized_session(
    service: ResumableUploadService,
    repository: Repository,
    current: CurrentUser,
    upload_id: str,
    *,
    touch: bool = True,
) -> tuple[dict[str, Any], Any, Any, Any]:
    try:
        session = service.get(upload_id, current.user_id, touch=touch)
    except ResumableError as exc:
        _raise_custom(exc)
        raise AssertionError("unreachable")
    assignment, course, clazz = require_enrolled_assignment(
        repository, current, str(session["assignmentId"])
    )
    return session, assignment, course, clazz


async def _read_limited_body(request: Request, limit: int) -> bytes:
    raw_length = request.headers.get("content-length")
    if raw_length:
        try:
            declared = int(raw_length)
        except ValueError:
            declared = -1
        if declared > limit:
            _raise_custom(
                ResumableError(
                    413,
                    "CHUNK_TOO_LARGE",
                    "分片超过服务端限制",
                    details={"limit": limit, "received": declared},
                )
            )
    chunks: list[bytes] = []
    received = 0
    async for part in request.stream():
        received += len(part)
        if received > limit:
            _raise_custom(
                ResumableError(
                    413,
                    "CHUNK_TOO_LARGE",
                    "分片超过服务端限制",
                    details={"limit": limit, "received": received},
                )
            )
        chunks.append(part)
    return b"".join(chunks)


def _upload_id_from_files(files: Any) -> Optional[str]:
    if not isinstance(files, list):
        return None
    for item in files:
        if isinstance(item, dict):
            value = item.get("resumableUploadId")
            if isinstance(value, str) and value:
                return value
    return None


def _payload_for_submission(submission: Submission, operation_id: str) -> dict[str, Any]:
    payload = serialize_submission(submission)
    files = list(submission.files or [])
    payload["file_name"] = ", ".join(str(item.get("name", "")) for item in files)
    payload["totalSize"] = sum(int(item.get("size", 0) or 0) for item in files)
    payload["operationId"] = operation_id
    return payload


def _student_storage_prefix(course_name: str, assignment_title: str, student: Any) -> str:
    student_label = student.student_id or student.account
    if student.name:
        student_label = f"{student_label}_{student.name}"
    return f"{course_name}/{assignment_title}/{student_label}"


def _assert_can_complete(
    repository: Repository,
    current: CurrentUser,
    assignment_id: str,
    received_at: datetime,
) -> None:
    """完成提交前的第二次范围与截止复核。"""
    assignment, _course, _clazz = require_enrolled_assignment(
        repository, current, assignment_id
    )
    if to_naive_cn(received_at) > assignment.deadline:
        raise http_exception_for(ErrorCode.DEADLINE_PASSED)
    if repository.archive_exists_for_assignment(assignment.id):
        raise HTTPException(
            status_code=409,
            detail={
                "error_code": "ASSIGNMENT_ARCHIVE_LOCKED",
                "message": "该作业已进入归档流程，不能继续提交",
                "details": {},
            },
        )


def _assert_recovered_submission_receipt(
    repository: Repository,
    current: CurrentUser,
    assignment_id: str,
    submitted_at: datetime,
) -> None:
    """Allow idempotent receipt recovery after the original transaction won."""

    assignment, _course, _clazz = require_enrolled_assignment(
        repository, current, assignment_id
    )
    if to_naive_cn(submitted_at) > assignment.deadline:
        raise http_exception_for(ErrorCode.DEADLINE_PASSED)


@router.post("", summary="创建多文件断点上传")
def create_resumable_upload(
    payload: CreateResumableUploadRequest,
    current: CurrentUser = Depends(require_roles("student")),
    repository: Repository = Depends(get_repository),
    service: ResumableUploadService = Depends(get_resumable_upload_service),
    now: datetime = Depends(now_provider),
    limits: TransferLimits = Depends(get_transfer_limits),
) -> dict[str, Any]:
    if not _OPERATION_RE.fullmatch(payload.operationId):
        _raise_custom(
            ResumableError(400, "INVALID_OPERATION_ID", "幂等操作 ID 只能包含字母、数字和 ._:-")
        )
    assignment, course, _clazz = require_enrolled_assignment(
        repository, current, payload.assignmentId
    )
    student = repository.get_user(current.user_id)
    if student is None:
        raise http_exception_for(ErrorCode.FORBIDDEN)
    if to_naive_cn(now) > assignment.deadline:
        raise http_exception_for(ErrorCode.DEADLINE_PASSED)
    total_limit = effective_total_bytes(limits, assignment.max_file_size_mb)
    files = [
        ResumableFileInput(
            client_id=item.clientId,
            name=item.name,
            size=item.size,
            last_modified=item.lastModified,
            content_type=item.type,
            sha256=item.sha256,
        )
        for item in payload.files
    ]
    try:
        return service.create(
            assignment_id=assignment.id,
            course_id=course.id,
            student_id=student.id,
            operation_id=payload.operationId,
            files=files,
            allowed_extensions=list(assignment.allowed_extensions),
            max_file_bytes=int(assignment.max_file_size_mb) * 1024 * 1024,
            total_limit_bytes=total_limit,
        )
    except ResumableError as exc:
        _raise_custom(exc)
        raise AssertionError("unreachable")


@router.get("/{upload_id}", summary="查询断点上传与已传分片")
def get_resumable_upload(
    upload_id: str,
    current: CurrentUser = Depends(require_roles("student")),
    repository: Repository = Depends(get_repository),
    service: ResumableUploadService = Depends(get_resumable_upload_service),
) -> dict[str, Any]:
    session, _assignment, _course, _clazz = _load_authorized_session(
        service, repository, current, upload_id
    )
    return session


@router.post("/{upload_id}/verify", summary="校验全部已传分片和整文件摘要")
def verify_resumable_upload(
    upload_id: str,
    current: CurrentUser = Depends(require_roles("student")),
    repository: Repository = Depends(get_repository),
    service: ResumableUploadService = Depends(get_resumable_upload_service),
) -> dict[str, Any]:
    session, _assignment, _course, _clazz = _load_authorized_session(
        service, repository, current, upload_id, touch=False
    )
    try:
        return service.verify(upload_id, current.user_id)
    except ResumableError as exc:
        _raise_custom(exc)
        raise AssertionError("unreachable")


@router.put(
    "/{upload_id}/files/{file_id}/chunks/{chunk_index}",
    summary="上传或幂等重传一个分片",
)
async def upload_resumable_chunk(
    upload_id: str,
    file_id: str,
    chunk_index: int,
    request: Request,
    current: CurrentUser = Depends(require_roles("student")),
    repository: Repository = Depends(get_repository),
    service: ResumableUploadService = Depends(get_resumable_upload_service),
    limits: TransferLimits = Depends(get_transfer_limits),
) -> dict[str, Any]:
    if chunk_index < 0:
        _raise_custom(
            ResumableError(422, "INVALID_CHUNK_INDEX", "分片序号必须为非负整数")
        )
    _session, _assignment, _course, _clazz = _load_authorized_session(
        service, repository, current, upload_id, touch=False
    )
    try:
        target = service.chunk_target(
            upload_id, file_id, current.user_id, chunk_index
        )
    except ResumableError as exc:
        _raise_custom(exc)
        raise AssertionError("unreachable")
    expected = int(target["expectedSize"])
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > expected:
                _raise_custom(
                    ResumableError(
                        422,
                        "INVALID_CHUNK_SIZE",
                        "分片字节数与声明不一致",
                        details={"expected": expected, "received": int(content_length)},
                    )
                )
        except ValueError:
            pass
    data = await _read_limited_body(request, int(target["chunkSize"]))
    provided = request.headers.get("x-chunk-sha256", "")
    if not provided:
        _raise_custom(
            ResumableError(422, "MISSING_CHUNK_DIGEST", "缺少 X-Chunk-SHA256 请求头")
        )
    try:
        return await anyio.to_thread.run_sync(
            lambda: service.put_chunk(
                upload_id=upload_id,
                file_id=file_id,
                student_id=current.user_id,
                chunk_index=chunk_index,
                data=data,
                chunk_sha256=provided,
            )
        )
    except ResumableError as exc:
        _raise_custom(exc)
        raise AssertionError("unreachable")


def _find_completed_upload(
    repository: Repository, student_id: str, assignment_id: str, upload_id: str
) -> Optional[Submission]:
    existing = repository.get_submission_for(student_id, assignment_id)
    if existing is None or _upload_id_from_files(existing.files) != upload_id:
        return None
    return existing


@router.post("/{upload_id}/complete", summary="幂等完成断点上传并保存作业提交")
async def complete_resumable_upload(
    upload_id: str,
    payload: CompleteResumableUploadRequest,
    background_tasks: BackgroundTasks,
    current: CurrentUser = Depends(require_roles("student")),
    repository: Repository = Depends(get_repository),
    storage: StorageService = Depends(get_storage_service),
    email_service: EmailService = Depends(get_email_service),
    service: ResumableUploadService = Depends(get_resumable_upload_service),
    now: datetime = Depends(now_provider),
    limits: TransferLimits = Depends(get_transfer_limits),
) -> Any:
    session, assignment, course, _clazz = _load_authorized_session(
        service, repository, current, upload_id, touch=False
    )
    student = repository.get_user(current.user_id)
    if student is None:
        raise http_exception_for(ErrorCode.FORBIDDEN)
    if len(payload.comment) > limits.max_comment_chars:
        raise http_exception_for(
            ErrorCode.FIELD_TOO_LONG,
            message=f"备注最多 {limits.max_comment_chars} 个字符",
            details={"field": "comment", "limit": limits.max_comment_chars},
        )
    submitted_at = to_naive_cn(now)
    # 完成入口先复核范围/截止；组装与存储完成后再持锁复核一次。
    _assert_can_complete(repository, current, assignment.id, submitted_at)

    try:
        claim = service.claim_completion(upload_id, current.user_id)
    except ResumableError as exc:
        _raise_custom(exc)
        raise AssertionError("unreachable")
    if claim["status"] == "completed":
        return {"status": "completed", "submission": claim["receipt"]}
    if claim["status"] == "in_progress":
        return JSONResponse(
            status_code=202,
            content={
                "status": "committing",
                "uploadId": upload_id,
                "message": "另一个完成请求正在处理，请查询上传状态",
            },
        )

    lease_token = str(claim["leaseToken"])
    saved_ids: list[str] = []
    assembled_dir: Optional[str] = None
    committed = False
    old_files: list[dict[str, Any]] = []
    receipt: Optional[dict[str, Any]] = None
    should_notify = False
    lock_handle: Optional[tuple[int, os.PathLike[str] | str]] = None

    try:
        # 上次请求可能在业务库提交后、扩展元数据写入前中断。业务提交中的
        # resumableUploadId 是恢复凭据，不依赖暂存文件仍在。
        recovered = _find_completed_upload(
            repository, student.id, assignment.id, upload_id
        )
        if recovered is not None:
            lock_handle = await anyio.to_thread.run_sync(
                service.acquire_finalize_lock, student.id, assignment.id
            )
            gate = service.check_can_finalize(upload_id, student.id, lease_token)
            if not gate["can_finalize"]:
                service.mark_stale(upload_id, lease_token)
                return JSONResponse(
                    status_code=409,
                    content={
                        "detail": {
                            "error_code": "STALE_UPLOAD",
                            "message": "另一个更新版本已经完成，旧回传不会覆盖新回执",
                            "details": {"latestReceipt": gate.get("latestReceipt")},
                        }
                    },
                )
            _assert_recovered_submission_receipt(
                repository, current, assignment.id, submitted_at
            )
            receipt = _payload_for_submission(recovered, str(session["operationId"]))
            try:
                should_notify = service.mark_completed(upload_id, lease_token, receipt)
            except Exception:
                logger.exception("恢复断点提交回执时写入扩展元数据失败：upload=%s", upload_id)
                service.release_claim(upload_id, lease_token)
            await anyio.to_thread.run_sync(service.release_finalize_lock, lock_handle)
            lock_handle = None
            return {"status": "completed", "submission": receipt}

        assembled_root = service.session_directory(upload_id) / f"assembled-{lease_token}"
        assembled_dir = str(assembled_root)
        try:
            verified = await anyio.to_thread.run_sync(
                service.assemble_verified,
                upload_id,
                student.id,
                assembled_root,
            )
        except ResumableError:
            raise
        except Exception as exc:
            logger.exception("断点上传整单校验失败：upload=%s", upload_id)
            raise ResumableError(500, "RESUME_VERIFY_FAILED", "文件整单校验失败") from exc

        storage_prefix = _student_storage_prefix(course.name, assignment.title, student)
        for item in verified:
            staged = StagedUpload(
                filename=str(item["name"]),
                path=item["path"],
                size=int(item["size"]),
                sha256=str(item["sha256"]),
                content_type=str(item["type"]),
                chunks=int(item["chunks"]),
            )
            result = await save_staged_upload(
                storage,
                staged,
                prefix=storage_prefix,
                timeout_seconds=limits.storage_timeout_seconds,
            )
            if not result.ok:
                assert result.error_code is not None
                raise http_exception_for(result.error_code)
            assert result.storage_id is not None
            saved_ids.append(result.storage_id)

        final_files = [
            {
                "name": str(item["name"]),
                "size": int(item["size"]),
                "type": os.path.splitext(str(item["name"]))[1].lower(),
                "storageId": storage_id,
                "sha256": str(item["sha256"]),
                "operationId": str(session["operationId"]),
                "resumableUploadId": upload_id,
            }
            for item, storage_id in zip(verified, saved_ids)
        ]

        lock_handle = await anyio.to_thread.run_sync(
            service.acquire_finalize_lock, student.id, assignment.id
        )
        gate = service.check_can_finalize(upload_id, student.id, lease_token)
        if not gate["can_finalize"]:
            await cleanup_storage_ids(storage, saved_ids)
            saved_ids.clear()
            service.mark_stale(upload_id, lease_token)
            return JSONResponse(
                status_code=409,
                content={
                    "detail": {
                        "error_code": "STALE_UPLOAD",
                        "message": "另一个更新版本已经完成，旧回传不会覆盖新回执",
                        "details": {"latestReceipt": gate.get("latestReceipt")},
                    }
                },
            )
        # 组装和上传可能耗时较长；持锁写入前再次校验班级归属与截止时间。
        _assert_can_complete(repository, current, assignment.id, submitted_at)

        with assignment_write_lock(repository, assignment.id) as locked_assignment:
            if submitted_at > locked_assignment.deadline:
                raise http_exception_for(ErrorCode.DEADLINE_PASSED)
            if repository.archive_exists_for_assignment(assignment.id):
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error_code": "ASSIGNMENT_ARCHIVE_LOCKED",
                        "message": "该作业已进入归档流程，不能继续覆盖提交",
                        "details": {},
                    },
                )
            existing = repository.get_submission_for(student.id, assignment.id)
            old_files = list(existing.files or []) if existing is not None else []
            submission = repository.upsert_submission(
                student_id=student.id,
                assignment_id=assignment.id,
                files=final_files,
                comment=payload.comment,
                submitted_at=submitted_at,
            )
            receipt = serialize_submission(submission)
        committed = True
        receipt["file_name"] = ", ".join(str(item["name"]) for item in final_files)
        receipt["totalSize"] = sum(int(item["size"]) for item in final_files)
        receipt["operationId"] = str(session["operationId"])
        try:
            should_notify = service.mark_completed(upload_id, lease_token, receipt)
        except Exception:
            # 业务库已经成功，不能补偿删除新对象；保留 committing 状态让幂等重试恢复。
            logger.exception("作业已保存但断点上传回执未落元数据：upload=%s", upload_id)
            service.release_claim(upload_id, lease_token)
        await anyio.to_thread.run_sync(service.release_finalize_lock, lock_handle)
        lock_handle = None
    except BaseException as exc:
        if not committed:
            with anyio.CancelScope(shield=True):
                if saved_ids:
                    await cleanup_storage_ids(storage, saved_ids)
                service.release_claim(upload_id, lease_token)
        if isinstance(exc, ResumableError):
            _raise_custom(exc)
        raise
    finally:
        if lock_handle is not None:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(service.release_finalize_lock, lock_handle)
        if assembled_dir:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(shutil.rmtree, assembled_dir, True)

    if committed and receipt is not None:
        cleanup = await cleanup_replaced_files(
            repository, storage, old_files, set(saved_ids)
        )
        receipt["cleanup"] = cleanup.as_dict()
        if should_notify:
            record = SubmissionRecord(
                submission_id=str(receipt["id"]),
                assignment_title=assignment.title,
                submitted_at=submitted_at,
                file_name=str(receipt["file_name"]),
            )
            background_tasks.add_task(email_service.notify_submission, record, student.email)
        return {"status": "completed", "submission": receipt}

    raise AssertionError("unreachable")


@router.delete("/{upload_id}", summary="取消断点上传并清理暂存文件")
def cancel_resumable_upload(
    upload_id: str,
    current: CurrentUser = Depends(require_roles("student")),
    repository: Repository = Depends(get_repository),
    service: ResumableUploadService = Depends(get_resumable_upload_service),
) -> dict[str, Any]:
    _session, _assignment, _course, _clazz = _load_authorized_session(
        service, repository, current, upload_id, touch=False
    )
    try:
        return service.cancel(upload_id, current.user_id)
    except ResumableError as exc:
        _raise_custom(exc)
        raise AssertionError("unreachable")
