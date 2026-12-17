"""作业路由。

所有列表和写入都执行课程/班级归属校验。允许文件类型必须是前端支持的 token，
最大单文件大小严格限制在 1–500 MB；响应继续使用北京时间字符串和数组结构。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.access import require_manage_assignment, require_manage_course
from app.api.deps import (
    CurrentUser,
    get_repository,
    now_provider,
    require_roles,
    to_naive_cn,
)
from app.api.errors import http_exception_for
from app.api.serializers import serialize_assignment
from app.core.errors import ErrorCode
from app.core.validators import validate_deadline, validate_required
from app.repository import Repository
from app.services.assignment_lock import assignment_write_lock

__all__ = ["router"]

router = APIRouter(prefix="/assignments", tags=["assignments"])

_ALLOWED_FILE_TYPES = {
    ".md",
    ".pdf",
    ".docx",
    ".doc",
    ".xlsx",
    ".pptx",
    ".jpg",
    ".jpeg",
    ".png",
    ".zip",
    ".rar",
    ".7z",
    ".txt",
    ".py",
    ".java",
    ".c",
    ".cpp",
    "*",
}
_EXT_RE = re.compile(r"^\.[a-z0-9]{1,16}$")


class AssignmentPayload(BaseModel):
    title: str = Field(..., description="作业标题")
    content: str = Field(default="", description="作业说明")
    courseId: str = Field(..., description="关联课程标识")
    allowedFileTypes: list[str] = Field(default_factory=list, description="允许的文件类型")
    maxFileSizeMB: int = Field(default=20, description="最大文件大小（MB，1–500）")
    deadline: datetime = Field(..., description="截止时间")


def _normalize_file_types(values: list[str]) -> list[str]:
    if not values:
        raise http_exception_for(ErrorCode.NO_EXTENSION_SELECTED)
    normalized: list[str] = []
    for raw in values:
        if not isinstance(raw, str) or not raw.strip():
            raise http_exception_for(ErrorCode.EXTENSION_NOT_ALLOWED)
        token = raw.strip().lower()
        if token != "*" and not token.startswith("."):
            token = f".{token}"
        if token != "*" and not _EXT_RE.fullmatch(token):
            raise http_exception_for(ErrorCode.EXTENSION_NOT_ALLOWED)
        if token not in _ALLOWED_FILE_TYPES:
            raise http_exception_for(ErrorCode.EXTENSION_NOT_ALLOWED)
        if token not in normalized:
            normalized.append(token)
    if "*" in normalized:
        return ["*"]
    return normalized


def _normalize_and_validate_deadline(deadline: datetime, now: datetime) -> datetime:
    """把入参统一为北京时间 naive 值，并强制严格晚于服务端当前时间。"""
    normalized_deadline = to_naive_cn(deadline)
    normalized_now = to_naive_cn(now)
    result = validate_deadline(normalized_deadline, normalized_now)
    if not result.ok:
        raise http_exception_for(result.error_code or ErrorCode.INVALID_DEADLINE)
    return normalized_deadline


def _validate_payload(
    body: AssignmentPayload, repository: Repository, current: CurrentUser
) -> list[str]:
    if not validate_required(body.title) or not validate_required(body.courseId):
        raise http_exception_for(ErrorCode.MISSING_REQUIRED_FIELD)
    if len(body.title.strip()) > 100:
        raise http_exception_for(ErrorCode.FIELD_TOO_LONG)
    if body.maxFileSizeMB < 1 or body.maxFileSizeMB > 500:
        raise http_exception_for(ErrorCode.INVALID_MAX_FILE_SIZE)
    allowed_types = _normalize_file_types(body.allowedFileTypes)
    if current.role == "teacher":
        require_manage_course(repository, current, body.courseId)
    elif not repository.course_exists(body.courseId):
        raise http_exception_for(ErrorCode.COURSE_NOT_FOUND)
    return allowed_types


@router.get("", summary="作业列表")
def list_assignments(
    current: CurrentUser = Depends(require_roles("admin", "teacher", "student")),
    repository: Repository = Depends(get_repository),
) -> list[dict[str, Any]]:
    if current.role == "admin":
        assignments = repository.list_assignments()
    elif current.role == "teacher":
        assignments = repository.list_assignments(teacher_id=current.user_id)
    else:
        student = repository.get_user(current.user_id)
        assignments = (
            repository.list_assignments(class_id=student.class_id)
            if student is not None and student.class_id
            else []
        )
    return [serialize_assignment(a) for a in assignments]


@router.post("", summary="创建作业")
def create_assignment(
    body: AssignmentPayload,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
    now: datetime = Depends(now_provider),
) -> dict[str, Any]:
    allowed_types = _validate_payload(body, repository, current)
    deadline = _normalize_and_validate_deadline(body.deadline, now)
    with repository.transaction():
        assignment = repository.create_assignment(
            title=body.title.strip(),
            content=body.content,
            course_id=body.courseId,
            allowed_extensions=allowed_types,
            max_file_size_mb=body.maxFileSizeMB,
            deadline=deadline,
        )
    return serialize_assignment(assignment)


@router.put("/{assignment_id}", summary="更新作业")
def update_assignment(
    assignment_id: str,
    body: AssignmentPayload,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
    now: datetime = Depends(now_provider),
) -> dict[str, Any]:
    assignment = require_manage_assignment(repository, current, assignment_id)
    allowed_types = _validate_payload(body, repository, current)
    deadline = to_naive_cn(body.deadline)
    # 历史作业只编辑文字/限制时允许保留原截止时间；只有实际变更才要求未来。
    if deadline != assignment.deadline:
        deadline = _normalize_and_validate_deadline(deadline, now)
    with assignment_write_lock(repository, assignment_id) as locked:
        if repository.archive_exists_for_assignment(assignment_id):
            raise HTTPException(
                status_code=409,
                detail={
                    "error_code": "ASSIGNMENT_ARCHIVE_LOCKED",
                    "message": "作业已进入归档流程，不能再延期或修改",
                    "details": {},
                },
            )
        locked.title = body.title.strip()
        locked.content = body.content
        locked.course_id = body.courseId
        locked.allowed_extensions = allowed_types
        locked.max_file_size_mb = body.maxFileSizeMB
        locked.deadline = deadline
    return serialize_assignment(locked)


@router.delete("/{assignment_id}", summary="删除作业")
def delete_assignment(
    assignment_id: str,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
) -> dict[str, str]:
    require_manage_assignment(repository, current, assignment_id)
    with assignment_write_lock(repository, assignment_id):
        if repository.active_archive_exists_for_assignment(assignment_id):
            raise HTTPException(
                status_code=409,
                detail={
                    "error_code": "ARCHIVE_DELETE_REQUIRED",
                    "message": "作业存在归档记录，必须先由管理员完成归档删除",
                    "details": {},
                },
            )
        repository.delete_assignment(assignment_id)
    return {"status": "ok"}
