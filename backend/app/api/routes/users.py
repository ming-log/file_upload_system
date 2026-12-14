"""教职工账号管理路由（仅管理员）。

读响应永不含密码。创建和批量创建必须为每一行显式提供独立初始密码（至少 6 位）；
编辑时密码留空表示保留原值，非空则重新生成 Argon2id 哈希。最后一位管理员和在用
教师受删除/角色变更保护。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError

from app.api.deps import (
    CurrentUser,
    get_auth_service,
    get_repository,
    now_provider,
    require_roles,
)
from app.api.errors import http_exception_for
from app.api.serializers import serialize_user
from app.core.errors import ErrorCode
from app.core.validators import validate_email, validate_required
from app.db_constraints import DatabaseConstraintConflict
from app.repository import Repository
from app.services.auth_service import AuthService
from app.services.password_service import hash_password, password_validation_error
from app.services.shared_auth_state import SharedAuthState, to_epoch_seconds

__all__ = ["router"]

router = APIRouter(prefix="/users", tags=["users"])

_MANAGED_ROLES = {"admin", "teacher"}


class UserPayload(BaseModel):
    role: str = Field(..., description="用户角色：admin / teacher")
    account: str = Field(..., description="登录账号（系统内唯一）")
    name: str = Field(default="", description="姓名")
    email: str = Field(..., description="邮箱（必填）")
    password: str = Field(
        default="",
        description="初始密码（创建必填，至少 6 位）；编辑留空表示不修改",
    )


class BatchCreateRequest(BaseModel):
    records: list[UserPayload] = Field(default_factory=list)


class BatchFailureModel(BaseModel):
    row_id: int | str
    reason: str


class BatchResultResponse(BaseModel):
    success_count: int
    failure_count: int
    failures: list[BatchFailureModel] = Field(default_factory=list)


class ResetPasswordRequest(BaseModel):
    newPassword: str = Field(..., description="新密码（至少 6 位）")


class ResetPasswordResponse(BaseModel):
    status: str = Field(default="ok")
    revokedSessions: int = Field(default=0, description="被撤销的旧会话数")
    access_token: Optional[str] = Field(
        default=None,
        description="当管理员重置自身密码时返回的新会话令牌，用于当前设备无缝续期",
    )


def _payload_error(
    repo: Repository,
    body: UserPayload,
    *,
    exclude_id: Optional[str] = None,
    require_password: bool,
) -> Optional[str]:
    role = body.role.strip().lower()
    account = body.account.strip()
    name = body.name.strip()
    email = body.email.strip()
    if not validate_required(role) or not validate_required(account):
        return ErrorCode.MISSING_REQUIRED_FIELD.value
    if role not in _MANAGED_ROLES:
        return ErrorCode.INVALID_ROLE.value
    if len(account) > 64 or len(name) > 64:
        return ErrorCode.FIELD_TOO_LONG.value
    if not validate_required(email):
        return ErrorCode.MISSING_REQUIRED_FIELD.value
    if len(email) > 254 or not validate_email(email).ok:
        return ErrorCode.INVALID_EMAIL_FORMAT.value
    # Staff accounts and student numbers are separate login namespaces, so a
    # student may legitimately use the same text as an administrator/teacher.
    if repo.account_exists(account, exclude_id=exclude_id):
        return ErrorCode.DUPLICATE_ACCOUNT.value
    if repo.email_exists(email, exclude_id=exclude_id):
        return "邮箱已被其他账号使用"
    if require_password or body.password != "":
        password_error = password_validation_error(body.password)
        if password_error is not None:
            return password_error
    return None


def _raise_payload_error(reason: str) -> None:
    try:
        code = ErrorCode(reason)
    except ValueError:
        raise http_exception_for(ErrorCode.MISSING_REQUIRED_FIELD, message=reason)
    raise http_exception_for(code)


def _protect_account_change(
    repo: Repository, user, *, new_role: str
) -> None:
    if user.role == "admin" and new_role != "admin" and repo.admin_count(exclude_id=user.id) == 0:
        raise http_exception_for(
            ErrorCode.FORBIDDEN, message="不能移除系统最后一位管理员"
        )
    if user.role == "teacher" and new_role != "teacher" and repo.teacher_is_in_use(user.id):
        raise http_exception_for(
            ErrorCode.FORBIDDEN, message="该教师仍负责班级或课程，请先移交"
        )


@router.get("", summary="用户列表")
def list_users(
    _user=Depends(require_roles("admin")),
    repository: Repository = Depends(get_repository),
) -> list[dict[str, Any]]:
    users = repository.list_users(roles=list(_MANAGED_ROLES))
    return [serialize_user(u) for u in users]


@router.post("", summary="创建用户")
def create_user(
    body: UserPayload,
    _user=Depends(require_roles("admin")),
    repository: Repository = Depends(get_repository),
) -> dict[str, Any]:
    error = _payload_error(repository, body, require_password=True)
    if error is not None:
        _raise_payload_error(error)
    password_hash = hash_password(body.password)
    try:
        with repository.transaction():
            user = repository.create_user(
                role=body.role.strip().lower(),
                account=body.account.strip(),
                name=body.name.strip(),
                email=body.email.strip(),
                password=password_hash,
            )
    except DatabaseConstraintConflict as error:
        raise http_exception_for(error.error_code) from error
    return serialize_user(user)


@router.put("/{user_id}", summary="更新用户")
def update_user(
    user_id: str,
    body: UserPayload,
    _user=Depends(require_roles("admin")),
    repository: Repository = Depends(get_repository),
) -> dict[str, Any]:
    user = repository.get_user(user_id)
    if user is None or user.role not in _MANAGED_ROLES:
        raise http_exception_for(ErrorCode.MISSING_REQUIRED_FIELD, message="用户不存在")
    error = _payload_error(
        repository, body, exclude_id=user_id, require_password=False
    )
    if error is not None:
        _raise_payload_error(error)
    new_role = body.role.strip().lower()
    _protect_account_change(repository, user, new_role=new_role)
    password_hash = hash_password(body.password) if body.password != "" else None
    try:
        with repository.transaction():
            repository.update_staff_user(
                user.id,
                role=new_role,
                account=body.account.strip(),
                name=body.name.strip(),
                email=body.email.strip(),
                password=password_hash,
            )
    except DatabaseConstraintConflict as error:
        raise http_exception_for(error.error_code) from error
    return serialize_user(user)


@router.delete("/{user_id}", summary="删除用户")
def delete_user(
    user_id: str,
    _user=Depends(require_roles("admin")),
    repository: Repository = Depends(get_repository),
) -> dict[str, str]:
    user = repository.get_user(user_id)
    if user is None:
        raise http_exception_for(ErrorCode.MISSING_REQUIRED_FIELD, message="用户不存在")
    if user.role == "admin" and repository.admin_count(exclude_id=user.id) == 0:
        raise http_exception_for(
            ErrorCode.FORBIDDEN, message="不能删除系统最后一位管理员"
        )
    if user.role == "teacher" and repository.teacher_is_in_use(user.id):
        raise http_exception_for(
            ErrorCode.FORBIDDEN, message="该教师仍负责班级或课程，请先移交"
        )
    with repository.transaction():
        repository.delete_user(user_id)
    return {"status": "ok"}


@router.post(
    "/{user_id}/reset-password",
    response_model=ResetPasswordResponse,
    summary="管理员重置教职工密码",
)
def reset_user_password(
    user_id: str,
    body: ResetPasswordRequest,
    request: Request,
    current: CurrentUser = Depends(require_roles("admin")),
    repository: Repository = Depends(get_repository),
    auth_service: AuthService = Depends(get_auth_service),
    now: datetime = Depends(now_provider),
) -> ResetPasswordResponse:
    user = repository.get_user(user_id)
    if user is None or user.role not in _MANAGED_ROLES:
        raise http_exception_for(ErrorCode.MISSING_REQUIRED_FIELD, message="用户不存在")
    password_error = password_validation_error(body.newPassword)
    if password_error is not None:
        raise http_exception_for(
            ErrorCode.MISSING_REQUIRED_FIELD, message=password_error
        )
    password_hash = hash_password(body.newPassword)
    epoch_now = to_epoch_seconds(now)
    state = SharedAuthState(repository.session, secret_key=auth_service.secret_key)
    new_token: Optional[str] = None
    with repository.transaction():
        user.password = password_hash
        revoked = state.revoke_all_sessions(user_id=user.id, now=epoch_now)
        if user.id == current.user_id:
            new_token = auth_service.issue_session_for_user(
                user,
                now,
                user_agent=request.headers.get("user-agent", "")[:512],
                commit=False,
            )
    return ResetPasswordResponse(
        status="ok",
        revokedSessions=revoked,
        access_token=new_token,
    )


@router.post("/batch", response_model=BatchResultResponse, summary="批量创建用户")
def batch_create_users(
    body: BatchCreateRequest,
    _user=Depends(require_roles("admin")),
    repository: Repository = Depends(get_repository),
) -> BatchResultResponse:
    if not body.records:
        raise http_exception_for(ErrorCode.EMPTY_BATCH)

    failures: list[BatchFailureModel] = []
    success = 0
    for index, rec in enumerate(body.records):
        error = _payload_error(repository, rec, require_password=True)
        if error is not None:
            failures.append(BatchFailureModel(row_id=index, reason=error))
            continue
        try:
            password_hash = hash_password(rec.password)
            with repository.transaction():
                repository.create_user(
                    role=rec.role.strip().lower(),
                    account=rec.account.strip(),
                    name=rec.name.strip(),
                    email=rec.email.strip(),
                    password=password_hash,
                )
        except DatabaseConstraintConflict as error:
            failures.append(
                BatchFailureModel(row_id=index, reason=error.error_code.value)
            )
            continue
        except SQLAlchemyError:
            failures.append(BatchFailureModel(row_id=index, reason="保存失败"))
            continue
        success += 1
    return BatchResultResponse(
        success_count=success, failure_count=len(failures), failures=failures
    )
