"""认证路由（公共端点，无需令牌）。

登录分两类：

* **学生登录**（默认）：选择学校（取自已建班级去重）+ 学号 + 密码 + 图形验证码。
  学号仅在同校内唯一，故需配合学校定位。学生**首次登录后必须完成邮箱验证并修改
  密码**（``GET /auth/login`` 返回 ``emailVerified=false`` 时，前端引导其走验证流程）。
* **教师登录**（管理员也走此入口，界面显示「教师登录」）：账号 + 密码，**无需验证码**。

邮箱验证与改密流程：
* ``POST /auth/email/send-code``：已认证用户向当前或待切换邮箱发送 6 位验证码。验证码
  与目标地址、用途绑定，但邮箱不会在此步骤切换。
* ``POST /auth/email/verify``：提交验证码 + 新密码；校验通过后才切换待验证邮箱、标记
  已验证并用 Argon2id 保存新密码。

辅助：
* ``GET /auth/schools``：返回已建班级去重的学校列表（学生登录下拉用）。
* ``GET /auth/captcha``：生成图形验证码（学生登录用）。
"""

from __future__ import annotations

import ipaddress
from datetime import datetime
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.api.deps import (
    CurrentUser,
    get_auth_service,
    get_captcha_service,
    get_current_user,
    get_email_service,
    get_email_verification_service,
    get_repository,
    now_provider,
)
from app.api.errors import http_exception_for
from app.core.errors import ErrorCode
from app.core.validators import validate_email, validate_required
from app.repository import Repository
from app.services.auth_service import AuthService
from app.services.captcha_service import CaptchaService
from app.services.email_verification_service import (
    EMAIL_PURPOSE_CHANGE,
    EMAIL_PURPOSE_VERIFY,
    EmailVerificationService,
)
from app.services.password_service import hash_password, password_validation_error
from app.services.shared_auth_state import (
    RateLimitExceeded,
    SharedAuthState,
    to_epoch_seconds,
)

__all__ = ["router"]

router = APIRouter(prefix="/auth", tags=["auth"])


# --------------------------------------------------------------------------- #
# 请求/响应模型                                                                 #
# --------------------------------------------------------------------------- #


class CaptchaResponse(BaseModel):
    captchaId: str = Field(..., description="验证码标识，登录时回传")
    image: str = Field(..., description="验证码图片（SVG data URL）")


class StudentLoginRequest(BaseModel):
    school: str = Field(..., description="所在学校（下拉选择）")
    studentId: str = Field(..., description="学号")
    password: str = Field(..., description="登录密码")
    captchaId: Optional[str] = Field(default=None, description="验证码标识")
    captcha: Optional[str] = Field(default=None, description="用户输入的验证码")


class TeacherLoginRequest(BaseModel):
    account: str = Field(..., description="教师/管理员账号")
    password: str = Field(..., description="登录密码")


class LoginResponse(BaseModel):
    access_token: str = Field(..., description="JWT 会话令牌")
    token_type: str = Field(default="bearer", description="令牌类型")
    user: dict[str, Any] = Field(..., description="当前登录用户信息")


class SendCodeResponse(BaseModel):
    status: str = Field(default="ok")
    email: str = Field(..., description="验证码发送到的邮箱（脱敏）")


class SendCodeRequest(BaseModel):
    email: Optional[str] = Field(default=None, description="学生首次验证时绑定的邮箱")


class VerifyEmailRequest(BaseModel):
    code: str = Field(..., description="邮箱验证码")
    newPassword: str = Field(..., description="新密码")


class LogoutResponse(BaseModel):
    status: str = Field(default="ok")
    revoked: bool = Field(..., description="当前服务端会话是否已撤销")


# --------------------------------------------------------------------------- #
# 辅助                                                                          #
# --------------------------------------------------------------------------- #


def _auth_user(repo: Repository, user_id: str) -> Optional[dict[str, Any]]:
    user = repo.get_user(user_id)
    if user is None:
        return None
    auth: dict[str, Any] = {
        "id": user.id,
        "role": user.role,
        "account": user.account,
        "name": user.name or "",
        "email": user.email or "",
        "avatar": user.avatar or "",
        "emailVerified": bool(user.email_verified),
    }
    if user.role == "student":
        auth["classId"] = user.class_id or ""
        clazz = repo.get_class(user.class_id) if user.class_id else None
        auth["school"] = clazz.school if clazz is not None else ""
    return auth


def _request_identity(request: Request) -> str:
    """返回用于限流的客户端身份。

    默认使用 ASGI 解析后的 client.host；只有直连方是回环/私网代理时才采纳首个
    X-Forwarded-For，避免公网客户端直接伪造头。生产代理仍应剥离并重写该头。
    """
    peer = request.client.host if request.client is not None else ""
    forwarded = request.headers.get("x-forwarded-for", "").split(",", 1)[0].strip()
    if forwarded:
        try:
            peer_address = ipaddress.ip_address(peer)
            if peer_address.is_loopback or peer_address.is_private:
                ipaddress.ip_address(forwarded)
                return forwarded
        except ValueError:
            pass
    return peer or "unknown"


def _rate_limit_error(exc: RateLimitExceeded) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail={
            "error_code": "RATE_LIMITED",
            "message": exc.message,
            "details": {"retry_after_seconds": exc.retry_after_seconds},
        },
        headers={"Retry-After": str(exc.retry_after_seconds)},
    )


def _user_agent(request: Request) -> str:
    return request.headers.get("user-agent", "")[:512]


def _mask_email(email: str) -> str:
    """对邮箱做轻度脱敏：保留首字符与域名，其余以 * 替代。"""
    local, _, domain = email.partition("@")
    if not domain:
        return email
    head = local[0] if local else ""
    return f"{head}***@{domain}"


# --------------------------------------------------------------------------- #
# 公共端点                                                                      #
# --------------------------------------------------------------------------- #


@router.get("/schools", summary="学校列表（学生登录下拉）")
def list_schools(
    repository: Repository = Depends(get_repository),
) -> list[str]:
    return repository.list_schools()


@router.get("/captcha", response_model=CaptchaResponse, summary="获取登录验证码")
def get_captcha(
    request: Request,
    captcha_service: CaptchaService = Depends(get_captcha_service),
    now: datetime = Depends(now_provider),
) -> CaptchaResponse:
    try:
        captcha_id, image = captcha_service.generate(
            to_epoch_seconds(now), identity=_request_identity(request)
        )
    except RateLimitExceeded as exc:
        raise _rate_limit_error(exc) from exc
    return CaptchaResponse(captchaId=captcha_id, image=image)


@router.post("/login/student", response_model=LoginResponse, summary="学生登录")
def login_student(
    body: StudentLoginRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
    repository: Repository = Depends(get_repository),
    captcha_service: CaptchaService = Depends(get_captcha_service),
    now: datetime = Depends(now_provider),
) -> LoginResponse:
    try:
        decision = auth_service.consume_request_limit(
            scope="login_student",
            subject=f"{_request_identity(request)}|{body.school}|{body.studentId}",
            now=now,
            limit=12,
            window_seconds=300,
        )
    except RateLimitExceeded as exc:
        raise _rate_limit_error(exc) from exc
    if not decision.allowed:
        raise _rate_limit_error(
            RateLimitExceeded(decision.retry_after_seconds, "登录尝试过于频繁，请稍后再试")
        )
    # 学生登录强制图形验证码。
    if not captcha_service.verify(
            body.captchaId, body.captcha, now=to_epoch_seconds(now)
        ):
        raise http_exception_for(ErrorCode.INVALID_CAPTCHA)

    result = auth_service.login_student(
        body.school,
        body.studentId,
        body.password,
        now,
        user_agent=_user_agent(request),
    )
    if not result.ok:
        assert result.error_code is not None
        raise http_exception_for(result.error_code)

    user = repository.get_student_by_school_and_id(body.school, body.studentId)
    assert result.token is not None and user is not None
    auth_user = _auth_user(repository, user.id)
    assert auth_user is not None
    return LoginResponse(access_token=result.token, token_type="bearer", user=auth_user)


@router.post("/login/teacher", response_model=LoginResponse, summary="教师/管理员登录")
def login_teacher(
    body: TeacherLoginRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
    repository: Repository = Depends(get_repository),
    now: datetime = Depends(now_provider),
) -> LoginResponse:
    try:
        decision = auth_service.consume_request_limit(
            scope="login_teacher",
            subject=f"{_request_identity(request)}|{body.account}",
            now=now,
            limit=12,
            window_seconds=300,
        )
    except RateLimitExceeded as exc:
        raise _rate_limit_error(exc) from exc
    if not decision.allowed:
        raise _rate_limit_error(
            RateLimitExceeded(decision.retry_after_seconds, "登录尝试过于频繁，请稍后再试")
        )
    # 教师/管理员登录无需验证码，且登录命名空间严格限定为教职工角色。
    user = repository.get_user_by_account(
        body.account, roles=("admin", "teacher")
    )
    if user is None:
        raise http_exception_for(ErrorCode.INVALID_CREDENTIALS)

    result = auth_service.login(
        body.account, body.password, now, user_agent=_user_agent(request)
    )
    if not result.ok:
        assert result.error_code is not None
        raise http_exception_for(result.error_code)

    assert result.token is not None and user is not None
    auth_user = _auth_user(repository, user.id)
    assert auth_user is not None
    return LoginResponse(access_token=result.token, token_type="bearer", user=auth_user)


# --------------------------------------------------------------------------- #
# 邮箱验证 + 改密（学生首次登录强制）                                            #
# --------------------------------------------------------------------------- #


@router.post("/email/send-code", response_model=SendCodeResponse, summary="发送邮箱验证码")
async def send_email_code(
    request: Request,
    body: SendCodeRequest | None = None,
    current: CurrentUser = Depends(get_current_user),
    repository: Repository = Depends(get_repository),
    email_service=Depends(get_email_service),
    verification: EmailVerificationService = Depends(get_email_verification_service),
    now: datetime = Depends(now_provider),
) -> SendCodeResponse:
    user = repository.get_user(current.user_id)
    if user is None:
        raise http_exception_for(ErrorCode.FORBIDDEN)
    requested_email = body.email if body is not None and body.email is not None else None
    target_email = (requested_email if requested_email is not None else user.email) or ""
    target_email = target_email.strip()
    if not validate_required(target_email) or not validate_email(target_email).ok:
        raise http_exception_for(
            ErrorCode.INVALID_EMAIL_FORMAT,
            message="邮箱缺失或格式不正确，请输入正确邮箱",
        )

    current_email = (user.email or "").strip()
    changing_email = target_email.lower() != current_email.lower()
    if changing_email and repository.email_exists(target_email, exclude_id=user.id):
        raise http_exception_for(
            ErrorCode.INVALID_EMAIL_FORMAT, message="该邮箱已被其他账号使用"
        )
    purpose = EMAIL_PURPOSE_CHANGE if changing_email else EMAIL_PURPOSE_VERIFY

    # 冷却/用户与 IP 限频由共享状态原子执行；邮箱只在验证成功后切换。
    try:
        code = verification.generate(
            user.id,
            to_epoch_seconds(now),
            email=target_email,
            purpose=purpose,
            rate_identity=_request_identity(request),
            enforce_limits=True,
        )
    except RateLimitExceeded as exc:
        raise _rate_limit_error(exc) from exc
    subject = "作业提交系统 - 邮箱验证码"
    mail_body = (
        f"您好，{user.name or ''}\n\n"
        f"您的邮箱验证码为：{code}\n"
        f"验证码 10 分钟内有效，请完成邮箱验证与密码修改。\n\n"
        f"如非本人操作，请忽略本邮件。"
    )
    sent = await email_service.send_message(target_email, subject, mail_body)
    if not sent:
        verification.discard(user.id)
        raise http_exception_for(
            ErrorCode.STORAGE_FAILED, message="验证码邮件发送失败，请稍后重试"
        )
    return SendCodeResponse(status="ok", email=_mask_email(target_email))


@router.post("/email/verify", summary="校验邮箱验证码并修改密码")
def verify_email(
    body: VerifyEmailRequest,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    repository: Repository = Depends(get_repository),
    verification: EmailVerificationService = Depends(get_email_verification_service),
    auth_service: AuthService = Depends(get_auth_service),
    now: datetime = Depends(now_provider),
) -> dict[str, Any]:
    user = repository.get_user(current.user_id)
    if user is None:
        raise http_exception_for(ErrorCode.FORBIDDEN)
    password_error = password_validation_error(body.newPassword)
    if password_error is not None:
        raise http_exception_for(
            ErrorCode.MISSING_REQUIRED_FIELD, message=password_error
        )

    try:
        consumed = verification.consume_result(
            user.id,
            body.code,
            to_epoch_seconds(now),
            rate_identity=_request_identity(request),
            enforce_limits=True,
        )
    except RateLimitExceeded as exc:
        raise _rate_limit_error(exc) from exc
    if not consumed.ok:
        message = {
            "expired": "验证码已过期，请重新发送",
            "used": "验证码已使用，请重新发送",
            "attempts_exhausted": "验证码错误次数过多，请重新发送",
        }.get(consumed.reason, "验证码错误或已过期")
        raise http_exception_for(
            ErrorCode.INVALID_CAPTCHA,
            message=message,
            details={"attempts_remaining": consumed.attempts_remaining},
        )
    current_email = (user.email or "").strip().lower()
    if consumed.purpose == EMAIL_PURPOSE_VERIFY and consumed.email != current_email:
        raise http_exception_for(
            ErrorCode.INVALID_CAPTCHA, message="验证码与当前邮箱不匹配"
        )
    if consumed.purpose == EMAIL_PURPOSE_CHANGE:
        if repository.email_exists(consumed.email, exclude_id=user.id):
            raise http_exception_for(
                ErrorCode.INVALID_EMAIL_FORMAT, message="该邮箱已被其他账号使用"
            )

    password_hash = hash_password(body.newPassword)
    epoch_now = to_epoch_seconds(now)
    state = SharedAuthState(repository.session, secret_key=auth_service.secret_key)
    with repository.transaction():
        if consumed.purpose == EMAIL_PURPOSE_CHANGE:
            user.email = consumed.email
        user.password = password_hash
        user.email_verified = True
        # 密码与邮箱变更后撤销全部旧会话，并在同一事务内签发当前客户端的新令牌。
        state.revoke_all_sessions(user_id=user.id, now=epoch_now)
        access_token = auth_service.issue_session_for_user(
            user,
            now,
            user_agent=_user_agent(request),
            commit=False,
        )
    auth_user = _auth_user(repository, user.id)
    assert auth_user is not None
    return {
        "status": "ok",
        "user": auth_user,
        "access_token": access_token,
        "token_type": "bearer",
    }


@router.post("/logout", response_model=LogoutResponse, summary="撤销当前服务端会话")
def logout(
    current: CurrentUser = Depends(get_current_user),
    auth_service: AuthService = Depends(get_auth_service),
    now: datetime = Depends(now_provider),
) -> LogoutResponse:
    if current.session_id is None:
        # get_current_user 默认拒绝无服务端会话的旧令牌；保留显式失败关闭。
        raise http_exception_for(ErrorCode.UNAUTHENTICATED, message="当前会话不可撤销，请重新登录")
    revoked = auth_service.revoke_session(
        user_id=current.user_id,
        session_id=current.session_id,
        now=now,
    )
    return LogoutResponse(status="ok", revoked=revoked)
