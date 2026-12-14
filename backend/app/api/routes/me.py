"""个人中心路由（当前登录用户的基本信息与改密）。

* ``GET /me`` —— 返回当前登录用户的完整基本信息（含头像、邮箱、是否已验证；
  学生附带学号、姓名、学校、班级）。
* ``PUT /me`` —— 更新当前用户可改的基本信息。姓名对教师/管理员可改；学生姓名由
  学校统一维护。头像可直接更新；邮箱变更必须通过
  ``/auth/email/send-code`` + ``/auth/email/verify``，验证成功后才会切换。

改密走邮箱验证：复用 :mod:`app.api.routes.auth` 的
``POST /auth/email/send-code`` 与 ``POST /auth/email/verify``（提交验证码 + 新密码）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.api.deps import (
    CurrentUser,
    get_auth_service,
    get_current_user,
    get_repository,
    now_provider,
)
from app.api.errors import http_exception_for
from app.core.clock import CHINA_TZ
from app.core.errors import ErrorCode
from app.core.validators import validate_email, validate_required
from app.repository import Repository
from app.services.auth_service import AuthService
from app.services.shared_auth_state import SessionRow

__all__ = ["router"]

router = APIRouter(prefix="/me", tags=["me"])

# 头像 data URL 大小上限（约 1.5MB base64，足够常见头像）。
_MAX_AVATAR_CHARS = 1_500_000


class UpdateMeRequest(BaseModel):
    name: Optional[str] = Field(default=None, description="姓名（教师/管理员可改；学生不可改）")
    email: Optional[str] = Field(default=None, description="电子邮箱")
    avatar: Optional[str] = Field(default=None, description="头像（base64 data URL），传空串可清除")


def _session_json(row: SessionRow, current_session_id: Optional[str]) -> dict[str, Any]:
    return {
        "id": row.id,
        "current": row.id == current_session_id,
        "createdAt": datetime.fromtimestamp(row.created_at, tz=CHINA_TZ).isoformat(),
        "expiresAt": datetime.fromtimestamp(row.expires_at, tz=CHINA_TZ).isoformat(),
        "userAgent": row.user_agent,
    }


def _serialize_me(repo: Repository, user) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": user.id,
        "role": user.role,
        "account": user.account,
        "name": user.name or "",
        "email": user.email or "",
        "avatar": user.avatar or "",
        "emailVerified": bool(user.email_verified),
    }
    if user.role == "student":
        data["studentId"] = user.student_id or ""
        data["classId"] = user.class_id or ""
        clazz = repo.get_class(user.class_id) if user.class_id else None
        data["school"] = clazz.school if clazz is not None else ""
        if clazz is not None:
            data["className"] = f"{clazz.grade} {clazz.major}"
    return data


@router.get("", summary="获取当前用户信息")
def get_me(
    current: CurrentUser = Depends(get_current_user),
    repository: Repository = Depends(get_repository),
) -> dict[str, Any]:
    user = repository.get_user(current.user_id)
    if user is None:
        raise http_exception_for(ErrorCode.FORBIDDEN)
    return _serialize_me(repository, user)


@router.get("/sessions", summary="列出当前用户的有效服务端会话")
def list_sessions(
    current: CurrentUser = Depends(get_current_user),
    auth_service: AuthService = Depends(get_auth_service),
    now: datetime = Depends(now_provider),
) -> dict[str, Any]:
    rows = auth_service.list_sessions(user_id=current.user_id, now=now)
    return {
        "currentSessionId": current.session_id,
        "items": [_session_json(row, current.session_id) for row in rows],
    }


@router.delete("/sessions", summary="撤销当前用户的其他全部会话")
def revoke_other_sessions(
    current: CurrentUser = Depends(get_current_user),
    auth_service: AuthService = Depends(get_auth_service),
    now: datetime = Depends(now_provider),
) -> dict[str, Any]:
    if current.session_id is None:
        raise http_exception_for(
            ErrorCode.UNAUTHENTICATED, message="当前会话无法确认，请重新登录"
        )
    count = auth_service.revoke_other_sessions(
        user_id=current.user_id,
        keep_session_id=current.session_id,
        now=now,
    )
    return {"status": "ok", "revokedCount": count}


@router.delete("/sessions/{session_id}", summary="撤销指定的当前用户会话")
def revoke_session(
    session_id: str,
    current: CurrentUser = Depends(get_current_user),
    auth_service: AuthService = Depends(get_auth_service),
    now: datetime = Depends(now_provider),
) -> dict[str, Any]:
    revoked = auth_service.revoke_session(
        user_id=current.user_id,
        session_id=session_id,
        now=now,
    )
    if not revoked:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "SESSION_NOT_FOUND",
                "message": "会话不存在、已撤销或不属于当前用户",
            },
        )
    return {
        "status": "ok",
        "revoked": True,
        "current": session_id == current.session_id,
    }


@router.put("", summary="更新当前用户基本信息")
def update_me(
    body: UpdateMeRequest,
    current: CurrentUser = Depends(get_current_user),
    repository: Repository = Depends(get_repository),
) -> dict[str, Any]:
    user = repository.get_user(current.user_id)
    if user is None:
        raise http_exception_for(ErrorCode.FORBIDDEN)
    if current.role == "student" and not current.email_verified:
        raise http_exception_for(
            ErrorCode.FORBIDDEN, message="请先完成邮箱验证后再修改个人信息"
        )

    # 邮箱只能通过验证码流程切换，避免未验证地址直接覆盖旧邮箱。
    if body.email is not None:
        new_email = body.email.strip()
        if not validate_required(new_email):
            raise http_exception_for(ErrorCode.MISSING_REQUIRED_FIELD, message="邮箱不能为空")
        if not validate_email(new_email).ok:
            raise http_exception_for(ErrorCode.INVALID_EMAIL_FORMAT)
        if new_email.lower() != (user.email or "").strip().lower():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error_code": "EMAIL_VERIFICATION_REQUIRED",
                    "message": "修改邮箱需先发送并验证验证码",
                },
            )

    # 头像：限制大小，传空串表示清除。
    if body.avatar is not None and len(body.avatar) > _MAX_AVATAR_CHARS:
        raise http_exception_for(
            ErrorCode.FILE_TOO_LARGE, message="头像图片过大，请压缩后重试"
        )

    # 姓名：仅教师/管理员可改；学生姓名由学校维护，忽略其改名请求。
    with repository.transaction():
        if body.name is not None and user.role in {"admin", "teacher"}:
            if validate_required(body.name):
                user.name = body.name.strip()
        if body.avatar is not None:
            user.avatar = body.avatar.strip() or None

    return _serialize_me(repository, user)
