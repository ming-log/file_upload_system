"""异步导出任务 API：创建、恢复历史、取消、重试与一次性下载。"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.adapters.storage_service import StorageService
from app.api.deps import CurrentUser, get_repository, get_storage_service, require_roles
from app.repository import Repository
from app.services.export_job_service import (
    ExportJobError,
    ExportJobService,
    schedule_inline_export_jobs,
)
from app.services.transfer_service import TransferLimits, get_transfer_limits

__all__ = ["router"]
router = APIRouter(prefix="/export-jobs", tags=["export-jobs"])


class CreateExportJobRequest(BaseModel):
    scopeType: Literal["assignment", "course"]
    scopeId: str
    exportType: Literal["archive", "status"] = "archive"


def _raise_job_error(exc: ExportJobError) -> None:
    raise HTTPException(
        status_code=exc.status_code,
        detail={"error_code": exc.code, "message": exc.message, "details": {}},
    ) from exc


def _service(
    repository: Repository,
    storage: StorageService,
    limits: TransferLimits,
) -> ExportJobService:
    return ExportJobService.from_repository(repository, storage, limits)


def _schedule_if_claimable(
    service: ExportJobService,
    repository: Repository,
    storage: StorageService,
    limits: TransferLimits,
    job_payloads: list[dict] | tuple[dict, ...],
) -> bool:
    """Only wake the inline executor when a response contains a nonterminal job.

    The empty-list polling path is intentionally side-effect free: it must not
    launch a thread, probe DDL, or attempt a no-op claim on every dashboard
    refresh.  ``has_claimable`` is a read-only covering-index probe; the claim
    itself still uses an atomic compare-and-set for multi-instance safety.
    """
    if not any(
        item.get("status") in {"queued", "retrying", "running"}
        for item in job_payloads
    ):
        return False
    if not service.store.has_claimable():
        return False
    return schedule_inline_export_jobs(repository.session.get_bind(), storage, limits)


@router.post("", summary="创建异步导出任务")
def create_export_job(
    payload: CreateExportJobRequest,
    background_tasks: BackgroundTasks,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
    storage: StorageService = Depends(get_storage_service),
    limits: TransferLimits = Depends(get_transfer_limits),
) -> dict:
    service = _service(repository, storage, limits)
    try:
        job = service.enqueue(
            repository,
            current,
            scope_type=payload.scopeType,
            scope_id=payload.scopeId,
            export_type=payload.exportType,
        )
    except ExportJobError as exc:
        _raise_job_error(exc)
    # 默认单机无需常驻 worker：响应发出后由进程内有界线程池消费。独立 worker 可与
    # 其并行运行，数据库领取条件保证同一任务不会同时被两个进程成功领取。
    background_tasks.add_task(
        schedule_inline_export_jobs,
        repository.session.get_bind(),
        storage,
        limits,
    )
    return job


@router.get("", summary="按当前用户列出导出任务")
def list_export_jobs(
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, alias="pageSize", ge=1, le=100),
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
    storage: StorageService = Depends(get_storage_service),
    limits: TransferLimits = Depends(get_transfer_limits),
) -> dict:
    service = _service(repository, storage, limits)
    result = service.list_jobs(current, status=status, page=page, page_size=page_size)
    _schedule_if_claimable(service, repository, storage, limits, result["items"])
    return result


@router.get("/{job_id}", summary="读取当前用户的导出任务")
def get_export_job(
    job_id: str,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
    storage: StorageService = Depends(get_storage_service),
    limits: TransferLimits = Depends(get_transfer_limits),
) -> dict:
    service = _service(repository, storage, limits)
    try:
        job = service.get_job(current, job_id)
    except ExportJobError as exc:
        _raise_job_error(exc)
    _schedule_if_claimable(service, repository, storage, limits, [job])
    return job


@router.post("/{job_id}/cancel", summary="取消当前用户的导出任务")
def cancel_export_job(
    job_id: str,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
    storage: StorageService = Depends(get_storage_service),
    limits: TransferLimits = Depends(get_transfer_limits),
) -> dict:
    service = _service(repository, storage, limits)
    try:
        return service.cancel(current, job_id)
    except ExportJobError as exc:
        _raise_job_error(exc)


@router.post("/{job_id}/retry", summary="重试当前用户的失败导出任务")
def retry_export_job(
    job_id: str,
    background_tasks: BackgroundTasks,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
    storage: StorageService = Depends(get_storage_service),
    limits: TransferLimits = Depends(get_transfer_limits),
) -> dict:
    service = _service(repository, storage, limits)
    try:
        job = service.retry(current, job_id)
    except ExportJobError as exc:
        _raise_job_error(exc)
    background_tasks.add_task(
        schedule_inline_export_jobs,
        repository.session.get_bind(),
        storage,
        limits,
    )
    return job


@router.post("/{job_id}/download-token", summary="创建一次性短时下载凭据")
def create_export_download_token(
    job_id: str,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
    storage: StorageService = Depends(get_storage_service),
    limits: TransferLimits = Depends(get_transfer_limits),
) -> dict:
    service = _service(repository, storage, limits)
    try:
        token = service.download_url(repository, current, job_id)
    except ExportJobError as exc:
        _raise_job_error(exc)
    # 本响应体只含短时一次性 URL，不包含 Bearer 令牌或对象存储内部路径。
    from fastapi.responses import JSONResponse

    return JSONResponse(token, headers={"Cache-Control": "no-store"})


@router.get("/downloads/{token}", summary="凭一次性短时凭据下载导出文件")
def download_export_artifact(
    token: str,
    repository: Repository = Depends(get_repository),
    storage: StorageService = Depends(get_storage_service),
    limits: TransferLimits = Depends(get_transfer_limits),
) -> FileResponse:
    service = _service(repository, storage, limits)
    try:
        artifact = service.resolve_download(repository, token)
    except ExportJobError as exc:
        _raise_job_error(exc)
    return FileResponse(
        artifact.path,
        media_type=artifact.media_type,
        filename=artifact.filename,
        content_disposition_type="attachment",
        headers={
            "Cache-Control": "no-store, private",
            "X-Content-Type-Options": "nosniff",
        },
    )
