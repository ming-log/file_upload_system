"""Assignment archive status, administrator controls and one-time downloads.

The route layer owns authorization and state transitions.  Deleting an archive
only moves it to ``deleting`` and records the administrator; the archive worker
owned by the background subsystem performs all irreversible object cleanup.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from typing import Any, BinaryIO, Iterator, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from starlette.background import BackgroundTask

from app.adapters.storage_service import StorageService
from app.api.access import (
    require_enrolled_assignment,
    require_manage_assignment,
)
from app.api.deps import CurrentUser, get_repository, get_storage_service, now_provider, require_roles
from app.api.errors import http_exception_for
from app.core.clock import CHINA_TZ
from app.core.errors import ErrorCode
from app.models import AssignmentArchive
from app.repository import Repository
from app.services.archive_package import (
    ZSTD_MAGIC,
    is_tar_zst_storage_id,
    stream_tar_zst_as_zip,
)
from app.services.submission_download_service import (
    ArchiveDownload,
    ArchiveDownloadError,
    create_archive_download_token,
    finish_archive_download_lease,
    resolve_archive_download_token,
    start_archive_download_lease,
)

__all__ = ["router"]

router = APIRouter(tags=["archives"])

_STATUSES = frozenset(
    {"queued", "running", "ready", "failed", "deleting", "deleted"}
)
_PAGE_DEFAULT = 20
_PAGE_MAX = 100


def _iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=CHINA_TZ)
    else:
        value = value.astimezone(CHINA_TZ)
    return value.isoformat(timespec="seconds")


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _can_download(
    repository: Repository,
    archive: AssignmentArchive,
    current: CurrentUser,
    now: datetime,
) -> bool:
    if (
        archive.status != "ready"
        or archive.archived_at is None
        or not archive.storage_id
        or archive.status in {"deleting", "deleted"}
    ):
        return False
    if current.role == "admin":
        return True
    if current.role != "teacher":
        return False
    course = repository.get_course(archive.course_id)
    if course is None or course.teacher_id != current.user_id:
        return False
    stored_now = (
        now.replace(tzinfo=None)
        if now.tzinfo is None
        else now.astimezone(CHINA_TZ).replace(tzinfo=None)
    )
    return archive.teacher_expires_at is not None and stored_now < archive.teacher_expires_at


def serialize_archive(
    repository: Repository,
    archive: AssignmentArchive,
    current: CurrentUser,
    *,
    now: datetime,
) -> dict[str, Any]:
    """Return only the public archive contract; never expose object keys."""

    progress = max(0, min(100, _as_int(archive.progress)))
    status = archive.status if archive.status in _STATUSES else "failed"
    return {
        "id": archive.id,
        "assignmentId": archive.assignment_id,
        "courseId": archive.course_id,
        "assignmentTitle": archive.assignment_title or "",
        "courseName": archive.course_name or "",
        "teacherName": archive.teacher_name or "",
        "status": status,
        "progress": progress,
        "archiveSize": _as_int(archive.archive_size),
        "originalSize": _as_int(archive.original_size),
        "fileCount": _as_int(archive.file_count),
        "archivedAt": _iso(archive.archived_at),
        "teacherExpiresAt": _iso(archive.teacher_expires_at),
        "cleanupStatus": archive.cleanup_status,
        "reminderSentAt": _iso(archive.reminder_sent_at),
        "errorMessage": archive.error_message,
        "canDownload": _can_download(repository, archive, current, now),
    }


def _archive_access(
    repository: Repository, current: CurrentUser, assignment_id: str
) -> None:
    if current.role == "admin":
        if repository.get_assignment(assignment_id) is None:
            raise http_exception_for(ErrorCode.ASSIGNMENT_NOT_FOUND)
    elif current.role == "teacher":
        require_manage_assignment(repository, current, assignment_id)
    else:
        require_enrolled_assignment(repository, current, assignment_id)


def _conflict(code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={"error_code": code, "message": message, "details": {}},
    )


def _archive_not_found() -> HTTPException:
    return HTTPException(
        status_code=404,
        detail={
            "error_code": "ARCHIVE_NOT_FOUND",
            "message": "归档记录不存在",
            "details": {},
        },
    )


@router.get("/assignments/{assignment_id}/archive", summary="查看作业归档状态")
def get_assignment_archive(
    assignment_id: str,
    current: CurrentUser = Depends(require_roles("admin", "teacher", "student")),
    repository: Repository = Depends(get_repository),
    now: datetime = Depends(now_provider),
) -> dict[str, Any]:
    _archive_access(repository, current, assignment_id)
    archive = repository.get_archive_by_assignment(assignment_id)
    return {
        "archive": (
            serialize_archive(repository, archive, current, now=now)
            if archive is not None
            else None
        )
    }


@router.get("/admin/archives", summary="管理员分页查询归档")
def list_admin_archives(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=_PAGE_DEFAULT, alias="pageSize", ge=1, le=_PAGE_MAX),
    q: str = Query(default="", max_length=200),
    status: str = Query(default=""),
    current: CurrentUser = Depends(require_roles("admin")),
    repository: Repository = Depends(get_repository),
    now: datetime = Depends(now_provider),
) -> dict[str, Any]:
    del current
    normalized_status = status.strip().lower()
    if normalized_status and normalized_status not in _STATUSES:
        raise http_exception_for(
            ErrorCode.MISSING_REQUIRED_FIELD,
            message="归档状态筛选值无效",
            details={"field": "status", "allowed": sorted(_STATUSES)},
        )
    items, total = repository.list_archives(
        page=page,
        page_size=page_size,
        query=q,
        status=normalized_status or None,
    )
    # The role dependency guarantees the viewer is an administrator.  Use a
    # fresh context for serialization so ``canDownload`` remains admin-scoped.
    admin = CurrentUser(role="admin", account="", user_id="")
    return {
        "items": [
            serialize_archive(repository, item, admin, now=now) for item in items
        ],
        "total": total,
    }


@router.get("/admin/archives/eligible", summary="历史作业补归档预览")
def list_archive_eligible(
    current: CurrentUser = Depends(require_roles("admin")),
    repository: Repository = Depends(get_repository),
    now: datetime = Depends(now_provider),
) -> dict[str, Any]:
    del current
    server_now = (
        now.replace(tzinfo=None)
        if now.tzinfo is None
        else now.astimezone(CHINA_TZ).replace(tzinfo=None)
    )
    rows = repository.list_archive_eligible_assignments(now=server_now)
    return {
        "items": [
            {
                "assignmentId": assignment.id,
                "assignmentTitle": assignment.title,
                "courseName": course.name,
                "deadline": _iso(assignment.deadline),
            }
            for assignment, course in rows
        ]
    }


@router.post("/admin/assignments/{assignment_id}/archive", summary="历史作业补归档入队")
def enqueue_historical_archive(
    assignment_id: str,
    current: CurrentUser = Depends(require_roles("admin")),
    repository: Repository = Depends(get_repository),
    now: datetime = Depends(now_provider),
) -> dict[str, Any]:
    del current
    assignment = repository.get_assignment(assignment_id)
    if assignment is None:
        raise http_exception_for(ErrorCode.ASSIGNMENT_NOT_FOUND)
    stored_now = (
        now.replace(tzinfo=None)
        if now.tzinfo is None
        else now.astimezone(CHINA_TZ).replace(tzinfo=None)
    )
    if assignment.deadline > stored_now:
        raise HTTPException(
            status_code=400,
            detail={
                "error_code": "ARCHIVE_DEADLINE_NOT_PASSED",
                "message": "只有已截止作业可以补归档",
                "details": {},
            },
        )
    if repository.archive_exists_for_assignment(assignment_id):
        raise _conflict("ARCHIVE_ALREADY_EXISTS", "该作业已有归档记录，请使用重试")
    course = repository.get_course(assignment.course_id)
    if course is None:
        raise http_exception_for(ErrorCode.COURSE_NOT_FOUND)
    snapshot = {
        "format": "assignment-archive-request-v1",
        "assignmentId": assignment.id,
        "assignmentTitle": assignment.title,
        "courseId": course.id,
        "courseName": course.name,
        "teacherId": course.teacher_id,
        "requestedAt": stored_now.isoformat(timespec="seconds"),
    }
    try:
        with repository.transaction():
            archive = repository.create_archive(
                assignment=assignment,
                course=course,
                snapshot_json=json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")),
                created_at=stored_now,
            )
    except IntegrityError as exc:
        raise _conflict("ARCHIVE_ALREADY_EXISTS", "该作业已有归档记录，请刷新后重试") from exc
    admin = CurrentUser(role="admin", account="", user_id="")
    return serialize_archive(repository, archive, admin, now=now)


@router.post("/archives/{archive_id}/download-token", summary="签发归档一次性下载链接")
def issue_archive_download_token(
    archive_id: str,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
    now: datetime = Depends(now_provider),
) -> JSONResponse:
    try:
        raw_token, expires_at = create_archive_download_token(
            repository, current, archive_id, now=now
        )
    except ArchiveDownloadError as exc:
        return _archive_error_response(exc.status_code, exc.code, exc.message)
    return JSONResponse(
        {
            "url": f"/api/archive-downloads/{raw_token}",
            "expiresAt": _iso(expires_at),
        },
        headers=_security_headers(),
    )


@router.post("/admin/archives/{archive_id}/retry", summary="重试失败的归档或清理阶段")
def retry_archive(
    archive_id: str,
    current: CurrentUser = Depends(require_roles("admin")),
    repository: Repository = Depends(get_repository),
    now: datetime = Depends(now_provider),
) -> dict[str, Any]:
    del current
    if repository.get_archive(archive_id) is None:
        raise _archive_not_found()
    stored_now = (
        now.replace(tzinfo=None)
        if now.tzinfo is None
        else now.astimezone(CHINA_TZ).replace(tzinfo=None)
    )
    with repository.transaction():
        archive = repository.session.scalar(
            select(AssignmentArchive)
            .where(AssignmentArchive.id == archive_id)
            .with_for_update()
        )
        if archive is None:
            raise _archive_not_found()
        if archive.status == "failed":
            archive.status = "queued"
            archive.progress = 0
            archive.error_message = None
            archive.cleanup_status = "pending"
            archive.cleanup_next_attempt_at = None
        elif archive.cleanup_status in {"failed", "partial", "retry", "deferred"} and archive.status in {
            "ready",
            "deleting",
        }:
            archive.cleanup_status = "pending"
            archive.cleanup_next_attempt_at = stored_now
            archive.cleanup_error = None
            archive.deletion_next_attempt_at = stored_now
            archive.deletion_error = None
        elif archive.status == "deleting" and (
            archive.deletion_error or archive.deletion_next_attempt_at is not None
        ):
            archive.deletion_next_attempt_at = stored_now
            archive.deletion_error = None
        elif archive.status == "deleting" and archive.cleanup_status == "pending":
            # Idempotent administrator refresh after an earlier click.
            archive.deletion_next_attempt_at = stored_now
        else:
            raise _conflict(
                "ARCHIVE_NOT_RETRYABLE",
                "当前归档阶段没有可重试的失败任务",
            )
        archive.updated_at = stored_now
    admin = CurrentUser(role="admin", account="", user_id="")
    return serialize_archive(repository, archive, admin, now=now)


@router.delete("/admin/archives/{archive_id}", summary="管理员确认彻底删除归档")
def delete_archive(
    archive_id: str,
    current: CurrentUser = Depends(require_roles("admin")),
    repository: Repository = Depends(get_repository),
    now: datetime = Depends(now_provider),
) -> dict[str, Any]:
    if repository.get_archive(archive_id) is None:
        raise _archive_not_found()
    stored_now = (
        now.replace(tzinfo=None)
        if now.tzinfo is None
        else now.astimezone(CHINA_TZ).replace(tzinfo=None)
    )
    with repository.transaction():
        archive = repository.session.scalar(
            select(AssignmentArchive)
            .where(AssignmentArchive.id == archive_id)
            .with_for_update()
        )
        if archive is None:
            raise _archive_not_found()
        if archive.status in {"deleting", "deleted"}:
            # DELETE is idempotent after the irreversible workflow starts.  A
            # second administrator must not overwrite the original operator,
            # deletion start time, retry deadline or worker audit fields.
            should_notify_worker = archive.status == "deleting"
        else:
            if archive.status != "ready" or archive.archived_at is None:
                raise _conflict(
                    "ARCHIVE_NOT_READY_FOR_DELETE",
                    "只有已正式发布且状态为 ready 的归档可以发起彻底删除",
                )
            archive.status = "deleting"
            archive.cleanup_status = "pending"
            archive.deleted_by = current.user_id
            archive.deletion_next_attempt_at = stored_now
            archive.deletion_error = None
            archive.updated_at = stored_now
            should_notify_worker = True
            # ``deleted_at`` is set by the background deletion worker only
            # after the object and residual originals are confirmed gone.
    if should_notify_worker:
        from app.archive_worker import notify_inline_worker

        notify_inline_worker()
    admin = CurrentUser(role="admin", account="", user_id=current.user_id)
    return serialize_archive(repository, archive, admin, now=now)


def _security_headers() -> dict[str, str]:
    return {
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }


def _archive_error_response(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "detail": {"error_code": code, "message": message, "details": {}}
        },
        headers=_security_headers(),
    )


def _safe_download_filename(filename: str) -> str:
    cleaned = str(filename or "assignment-archive.zip").replace("\\", "_").replace("/", "_")
    cleaned = re.sub(r"[\x00-\x1f\x7f]", "_", cleaned)
    for bad in (":", "*", "?", '"', "<", ">", "|"):
        cleaned = cleaned.replace(bad, "_")
    cleaned = cleaned.strip(". ")[:200] or "assignment-archive.zip"
    lowered = cleaned.lower()
    if lowered.endswith(".tar.zst"):
        cleaned = cleaned[:-8] + ".zip"
    elif lowered.endswith(".tzst"):
        cleaned = cleaned[:-5] + ".zip"
    return cleaned or "assignment-archive.zip"


def _content_disposition(filename: str) -> str:
    from urllib.parse import quote

    safe_name = _safe_download_filename(filename)
    ascii_fallback = (
        safe_name.encode("ascii", "ignore").decode("ascii").strip() or "assignment-archive.zip"
    )
    ascii_fallback = re.sub(r"[^A-Za-z0-9._() -]", "_", ascii_fallback)[:150].strip()
    quoted = quote(safe_name, safe="")
    return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quoted}"


def _download_headers(
    download: ArchiveDownload, *, transcoded: bool = False
) -> dict[str, str]:
    headers = _security_headers()
    headers.update(
        {
            "Content-Disposition": _content_disposition(download.filename),
            "Accept-Ranges": "none",
            "Content-Type": "application/zip",
            "X-Accel-Buffering": "no",
        }
    )
    if not transcoded and download.expected_size is not None:
        headers["Content-Length"] = str(download.expected_size)
    return headers


class _PrefixedStream:
    """将已预读的魔数前缀拼回原始存储流，供后续直接读取或 Zstd 解压。"""

    def __init__(self, prefix: bytes, stream: BinaryIO) -> None:
        self._prefix = memoryview(prefix)
        self._offset = 0
        self._stream = stream

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        if size == 0:
            return b""
        remaining = len(self._prefix) - self._offset
        if remaining <= 0:
            return self._stream.read(size)
        if size is None or size < 0:
            head = bytes(self._prefix[self._offset :])
            self._offset = len(self._prefix)
            tail = self._stream.read()
            return head + (tail or b"")
        if size <= remaining:
            chunk = bytes(self._prefix[self._offset : self._offset + size])
            self._offset += size
            return chunk
        head = bytes(self._prefix[self._offset :])
        self._offset = len(self._prefix)
        tail = self._stream.read(size - remaining)
        return head + (tail or b"")

    def close(self) -> None:
        _close_archive(self._stream)


def _read_stream_prefix(stream: BinaryIO, length: int = 4) -> bytes:
    buf = bytearray()
    while len(buf) < length:
        chunk = stream.read(length - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def _open_archive_stream(
    storage: StorageService, storage_id: str
) -> Optional[BinaryIO]:
    opener = getattr(storage, "open_stream", None)
    if not callable(opener):
        return None
    stream = opener(storage_id)
    return stream if stream is not None else None


def _iter_archive(stream: BinaryIO, chunk_size: int = 1024 * 1024) -> Iterator[bytes]:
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


def _close_archive(stream: BinaryIO) -> None:
    try:
        stream.close()
    except Exception:
        pass


@router.head("/archive-downloads/{token}", summary="探测归档下载凭据（不核销）")
def inspect_archive_download(
    token: str,
    repository: Repository = Depends(get_repository),
    now: datetime = Depends(now_provider),
) -> Response:
    try:
        download = resolve_archive_download_token(
            repository, token, now=now, consume=False
        )
    except ArchiveDownloadError as exc:
        return _archive_error_response(exc.status_code, exc.code, exc.message)
    transcoded = is_tar_zst_storage_id(download.storage_id)
    headers = _download_headers(download, transcoded=transcoded)
    if transcoded:
        return StreamingResponse(
            iter(()),
            status_code=200,
            media_type="application/zip",
            headers=headers,
        )
    return Response(
        status_code=200,
        media_type="application/zip",
        headers=headers,
    )


@router.get("/archive-downloads/{token}", summary="凭一次性链接流式下载归档 ZIP")
def download_archive(
    token: str,
    repository: Repository = Depends(get_repository),
    storage: StorageService = Depends(get_storage_service),
    now: datetime = Depends(now_provider),
) -> Response:
    try:
        download = resolve_archive_download_token(repository, token, now=now)
    except ArchiveDownloadError as exc:
        return _archive_error_response(exc.status_code, exc.code, exc.message)
    try:
        stream = _open_archive_stream(storage, download.storage_id)
    except Exception:
        stream = None
    if stream is None:
        try:
            finish_archive_download_lease(repository, download.token_hash, now=now)
        except Exception:
            pass
        return _archive_error_response(
            502, "STORAGE_FAILED", "归档文件不存在或暂时无法读取"
        )
    try:
        prefix = _read_stream_prefix(stream, len(ZSTD_MAGIC))
    except Exception:
        _close_archive(stream)
        try:
            finish_archive_download_lease(repository, download.token_hash, now=now)
        except Exception:
            pass
        return _archive_error_response(
            502, "STORAGE_FAILED", "归档文件不存在或暂时无法读取"
        )
    try:
        leased = start_archive_download_lease(
            repository, download.token_hash, now=now
        )
    except Exception:
        leased = False
    if not leased:
        try:
            finish_archive_download_lease(repository, download.token_hash, now=now)
        except Exception:
            pass
        _close_archive(stream)
        return _archive_error_response(
            409, "ARCHIVE_DOWNLOAD_INTERRUPTED", "归档下载租约无法建立，请重新申请"
        )
    prefixed = _PrefixedStream(prefix, stream)
    transcoded = prefix == ZSTD_MAGIC
    iterator = (
        stream_tar_zst_as_zip(prefixed) if transcoded else _iter_archive(prefixed)
    )
    return StreamingResponse(
        iterator,
        media_type="application/zip",
        headers=_download_headers(download, transcoded=transcoded),
        background=BackgroundTask(
            _finish_archive_download,
            repository,
            download.token_hash,
            stream,
        ),
    )


def _finish_archive_download(
    repository: Repository, token_hash: str, stream: BinaryIO
) -> None:
    try:
        finish_archive_download_lease(repository, token_hash)
    finally:
        _close_archive(stream)
