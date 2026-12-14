"""FastAPI 依赖注入工具（认证、持久化、存储接线）。

为对接前端（Figma 重写版）的全量 CRUD 接口，本模块提供精简而完整的依赖项：

* **持久化**：模块级默认引擎 + 会话工厂；:func:`get_session` 产出请求级会话，
  :func:`get_repository` 包装为 :class:`~app.repository.Repository`。
* **认证**：:func:`get_auth_service` 构造认证服务；:func:`get_current_user` 从
  ``Authorization: Bearer <token>`` 解析并校验令牌；:func:`require_roles` 做角色门控。
* **存储**：:func:`get_storage_service` 默认返回 :class:`LocalDiskStorageService`
  （本地磁盘，零外部依赖），可经环境变量 ``STORAGE_BACKEND=minio`` 切换为 MinIO。

角色统一使用小写：``admin`` / ``teacher`` / ``student``，与前端 ``Role`` 类型一致。
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from typing import Optional

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.config import load_app_env

# 尽早加载 .env，使下方存储/邮件/认证按需读取环境变量时配置已生效。
load_app_env()

from app.adapters.email_service import EmailService
from app.adapters.storage_service import (
    LocalDiskStorageService,
    MinioStorageService,
    StorageService,
)
from app.api.middleware import parse_bearer_token
from app.core.clock import now_cn, to_naive_cn as _to_naive_cn
from app.core.errors import ErrorCode
from app.db import (
    DEFAULT_DATABASE_URL,
    create_all,
    create_db_engine,
    create_session_factory,
)
from app.repository import Repository
from app.services.auth_service import SECRET_KEY, AuthService
from app.services.captcha_service import CaptchaService
from app.services.email_verification_service import EmailVerificationService
from app.services.shared_auth_state import SharedAuthState

__all__ = [
    "CurrentUser",
    "now_provider",
    "to_naive_cn",
    "get_engine",
    "get_session",
    "get_repository",
    "get_auth_service",
    "get_current_user",
    "require_roles",
    "get_storage_service",
    "get_email_service",
    "get_captcha_service",
    "get_email_verification_service",
]


# --------------------------------------------------------------------------- #
# 当前用户上下文                                                                #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CurrentUser:
    """已认证用户的请求级上下文（角色和验证状态来自数据库当前值）。"""

    role: str
    account: str
    user_id: str
    email_verified: bool = True
    session_id: Optional[str] = None


# --------------------------------------------------------------------------- #
# 时间提供者                                                                    #
# --------------------------------------------------------------------------- #


def now_provider() -> datetime:
    """返回当前北京时间（aware，UTC+8）。用作请求级"现在"的依赖注入提供者。"""
    return now_cn()


def to_naive_cn(value: datetime) -> datetime:
    """将 datetime 归一化为北京时间的 naive datetime（用于存储与比较）。"""
    return _to_naive_cn(value)


# --------------------------------------------------------------------------- #
# 持久化接线                                                                    #
# --------------------------------------------------------------------------- #

# 默认数据库连接串：优先 DATABASE_URL，缺省回退到项目内文件 SQLite（持久化数据）。
_DEFAULT_SQLITE = "sqlite+pysqlite:///./homework.db"
_DATABASE_URL: str = os.environ.get("DATABASE_URL", _DEFAULT_SQLITE)

_engine: Engine = create_db_engine(_DATABASE_URL)
create_all(_engine)
_session_factory = create_session_factory(_engine)


def get_engine() -> Engine:
    return _engine


def get_session() -> Iterator[Session]:
    """产出请求级数据库会话，并在请求结束后关闭。"""
    session = _session_factory()
    try:
        yield session
    finally:
        session.close()


def get_repository(session: Session = Depends(get_session)) -> Repository:
    return Repository(session)


def get_auth_service(repository: Repository = Depends(get_repository)) -> AuthService:
    return AuthService(repository)


# --------------------------------------------------------------------------- #
# 存储 / 邮件接线                                                               #
# --------------------------------------------------------------------------- #


@lru_cache(maxsize=1)
def _default_storage_service() -> StorageService:
    """构造（并缓存）默认存储服务：本地磁盘，或经环境变量切换为 MinIO。"""
    backend = os.getenv("STORAGE_BACKEND", "local").strip().lower()
    if backend == "minio":
        return MinioStorageService()
    return LocalDiskStorageService()


@lru_cache(maxsize=1)
def _default_email_service() -> EmailService:
    return EmailService()


def get_storage_service() -> StorageService:
    return _default_storage_service()


def get_email_service() -> EmailService:
    return _default_email_service()


def get_captcha_service(
    repository: Repository = Depends(get_repository),
) -> CaptchaService:
    """验证码服务绑定当前请求数据库，共享 TTL 状态跨实例生效。"""
    return CaptchaService(
        SharedAuthState(repository.session, secret_key=SECRET_KEY)
    )


def get_email_verification_service(
    repository: Repository = Depends(get_repository),
) -> EmailVerificationService:
    """邮箱验证码服务绑定当前请求数据库，不使用进程内验证码字典。"""
    return EmailVerificationService(
        SharedAuthState(repository.session, secret_key=SECRET_KEY)
    )


# --------------------------------------------------------------------------- #
# 认证注入                                                                      #
# --------------------------------------------------------------------------- #


def get_current_user(
    authorization: Optional[str] = Header(default=None),
    auth_service: AuthService = Depends(get_auth_service),
    now: datetime = Depends(now_provider),
) -> CurrentUser:
    """解析令牌并一次查询复核服务端会话、账户与当前凭据。

    新令牌必须同时满足：签名/过期有效、服务端会话未撤销未过期、账户仍存在、
    密码非空、角色/账号未变化、密码与邮箱指纹未变化。可由并发请求安全复用。
    """
    token = parse_bearer_token(authorization)
    result = auth_service.verify_token(token, now=now)
    authenticated = auth_service.authenticate_token(result, now=now)
    if authenticated is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error_code": ErrorCode.UNAUTHENTICATED.value,
                "message": "未认证：令牌缺失、无效、过期、已撤销或账户状态已变化",
            },
            headers={"WWW-Authenticate": "Bearer"},
        )
    user = authenticated.user
    return CurrentUser(
        role=user.role,
        account=user.account,
        user_id=user.id,
        email_verified=bool(user.email_verified),
        session_id=authenticated.session_id,
    )


def require_roles(*roles: str) -> Callable[..., CurrentUser]:
    """构造角色门控依赖；角色不匹配返回 403。"""
    allowed = frozenset(roles)

    def _dependency(current_user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if current_user.role not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": ErrorCode.FORBIDDEN.value,
                    "message": "权限不足：当前角色无权访问该资源",
                },
            )
        # 未验证学生只能访问 /me 与邮箱验证接口；这些接口使用
        # get_current_user，不经过本门控。
        if current_user.role == "student" and not current_user.email_verified:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": ErrorCode.FORBIDDEN.value,
                    "message": "请先完成邮箱验证后再访问业务数据",
                },
            )
        return current_user

    return _dependency
