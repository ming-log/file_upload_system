"""认证服务（Auth_Service）。

依据 design.md「Auth_Service」与需求 1（用户认证与登录）实现登录与令牌校验：

* :meth:`AuthService.login` —— 校验账号/密码非空 -> 查找用户 -> 校验存储密码非空
  -> 校验凭据匹配 -> 签发含 ``role`` 与 ``exp`` (= ``now + 30min``) 的 JWT。
* :meth:`AuthService.verify_token` —— 解析令牌；缺失/无效/过期 -> ``UNAUTHENTICATED``；
  有效 -> 返回 ``(role, account)``。

校验与时间计算复用 :mod:`app.core.validators` 中的纯函数（``validate_required``、
``compute_token_expiry``、``is_token_valid``），使过期判定可由调用方注入的 ``now``
确定性驱动、便于属性测试（参见 design.md Property 1–5）。

设计与安全决策
--------------

* **密码存储**：新写入的密码统一为 Argon2id 哈希。登录只校验哈希，历史明文账号
  继续兼容登录但不会在登录时自动迁移；迁移必须由运维在离线副本上显式执行。
* **令牌过期判定**：本服务**不**依赖 python-jose 的自动 ``exp`` 校验（其基于真实
  墙钟时间），而是关闭该校验并改用 :func:`is_token_valid` 对照调用方传入的 ``now``
  判断，从而保证确定性与可测试性。
* **JWT 时间声明编码（供下游中间件 task 16.1 参考）**：
    - ``iat`` / ``exp`` 以**整数 POSIX 时间戳**写入（秒精度）。
    - 编码：``calendar.timegm(dt.utctimetuple())``——naive datetime 视为 UTC，
      aware datetime 转换为 UTC，两者一致。
    - 解码：依据传入 ``now`` 的 tz 属性重建 ``expiry`` datetime（``now`` 为 naive ->
      重建为 naive-UTC；``now`` 为 aware -> 重建为 aware-UTC），再交由
      :func:`is_token_valid` 比较，避免 naive/aware 混用导致的比较异常。
* **密钥可配置**：``SECRET_KEY`` 默认取环境变量 ``AUTH_SECRET_KEY``，缺省提供一个
  仅供开发使用的占位值；生产环境必须通过环境变量注入强随机密钥。
"""

from __future__ import annotations

import calendar
import hashlib
import hmac
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from jose import JWTError, jwt
from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import ErrorCode
from app.core.validators import (
    compute_token_expiry,
    is_token_valid,
    validate_required,
)
from app.repository import Repository
from app.services.password_service import verify_password
from app.services.shared_auth_state import (
    RateLimitDecision,
    SessionRow,
    SharedAuthState,
    to_epoch_seconds,
)

__all__ = [
    "ALGORITHM",
    "SECRET_KEY",
    "AuthService",
    "AuthenticatedUser",
    "LoginResult",
    "TokenResult",
    "credential_fingerprint",
    "validate_secret_key_configuration",
]


# --------------------------------------------------------------------------- #
# 模块级配置                                                                    #
# --------------------------------------------------------------------------- #

#: JWT 签名算法（HMAC-SHA256）。
ALGORITHM: str = "HS256"

#: JWT 签名密钥。优先取环境变量 ``AUTH_SECRET_KEY``；缺省值仅供本地开发，
#: 生产环境必须通过环境变量注入强随机密钥。
_DEFAULT_SECRET_KEY = "dev-insecure-secret-change-me"
_INSECURE_SECRET_KEYS = {
    _DEFAULT_SECRET_KEY,
    "change-me-in-production",
    "changeme",
    "secret",
}


def validate_secret_key_configuration(
    *, secret_key: Optional[str] = None, environment: Optional[str] = None
) -> str:
    """解析 JWT 密钥，并在显式生产环境中拒绝缺失或弱密钥。

    开发与测试允许使用本地占位密钥；当 ``APP_ENV``/``ENVIRONMENT`` 为
    ``production``/``prod`` 时，必须提供至少 32 字符且不是占位值的独立密钥。
    """
    resolved = (
        secret_key
        if secret_key is not None
        else os.environ.get("AUTH_SECRET_KEY", "")
    ).strip()
    env_name = (
        environment
        if environment is not None
        else os.environ.get("APP_ENV", os.environ.get("ENVIRONMENT", ""))
    ).strip().lower()
    if env_name in {"production", "prod"}:
        if len(resolved) < 32 or resolved.lower() in _INSECURE_SECRET_KEYS:
            raise RuntimeError(
                "生产环境必须设置至少 32 字符的独立 AUTH_SECRET_KEY"
            )
    return resolved or _DEFAULT_SECRET_KEY


SECRET_KEY: str = validate_secret_key_configuration()

#: 旧令牌没有 sid/cred，无法逐会话撤销，也不能保证改密后立即失效。
#: 默认关闭；只在明确限时的升级窗口内可设为 true。
def _legacy_jwt_compat_enabled() -> bool:
    return os.getenv("AUTH_LEGACY_JWT_COMPAT", "false").strip().lower() in {
        "1", "true", "yes", "on"
    }


def credential_fingerprint(user, *, secret_key: Optional[str] = None) -> str:
    """生成不可逆凭据指纹，绑定当前密码哈希与邮箱。"""
    password = user.password or ""
    email = (user.email or "").strip().lower()
    key = (secret_key if secret_key is not None else SECRET_KEY).encode("utf-8")
    payload = f"{user.id}\x00{password}\x00{email}".encode("utf-8")
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


# --------------------------------------------------------------------------- #
# 结果类型                                                                      #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class LoginResult:
    """登录结果。

    Attributes:
        ok: 是否登录成功。
        error_code: 失败时对应的错误码；成功时为 ``None``。
        token: 成功时签发的 JWT 会话令牌；失败时为 ``None``（不返回令牌）。
        role: 成功时登录用户的角色；失败时为 ``None``。
    """

    ok: bool
    error_code: Optional[ErrorCode] = None
    token: Optional[str] = None
    role: Optional[str] = None

    @classmethod
    def success(cls, token: str, role: str) -> "LoginResult":
        return cls(ok=True, error_code=None, token=token, role=role)

    @classmethod
    def fail(cls, error_code: ErrorCode) -> "LoginResult":
        return cls(ok=False, error_code=error_code, token=None, role=None)


@dataclass(frozen=True)
class TokenResult:
    """令牌校验结果。

    Attributes:
        ok: 令牌是否有效。
        error_code: 无效时对应的错误码（恒为 ``UNAUTHENTICATED``）；有效时为 ``None``。
        role: 有效时令牌携带的角色；无效时为 ``None``。
        account: 有效时令牌携带的展示用账号；无效时为 ``None``。
        user_id: 有效时令牌主体（``sub``，全局唯一用户标识）；无效时为 ``None``。
    """

    ok: bool
    error_code: Optional[ErrorCode] = None
    role: Optional[str] = None
    account: Optional[str] = None
    user_id: Optional[str] = None
    session_id: Optional[str] = None
    credential: Optional[str] = None
    issued_at: Optional[int] = None
    account_claim_present: bool = True
    legacy_compat: bool = False

    @classmethod
    def success(
        cls,
        role: str,
        account: str,
        user_id: str,
        *,
        session_id: Optional[str] = None,
        credential: Optional[str] = None,
        issued_at: Optional[int] = None,
        account_claim_present: bool = True,
        legacy_compat: bool = False,
    ) -> "TokenResult":
        return cls(
            ok=True,
            error_code=None,
            role=role,
            account=account,
            user_id=user_id,
            session_id=session_id,
            credential=credential,
            issued_at=issued_at,
            account_claim_present=account_claim_present,
            legacy_compat=legacy_compat,
        )

    @classmethod
    def unauthenticated(cls) -> "TokenResult":
        return cls(
            ok=False,
            error_code=ErrorCode.UNAUTHENTICATED,
            role=None,
            account=None,
            user_id=None,
        )


@dataclass(frozen=True)
class AuthenticatedUser:
    """通过签名、服务端会话和当前凭据复核后的用户。"""

    user: object
    session_id: Optional[str]
    legacy_compat: bool = False


# --------------------------------------------------------------------------- #
# 时间戳编解码辅助（与下游中间件保持一致的约定）                                 #
# --------------------------------------------------------------------------- #


def _to_timestamp(dt: datetime) -> int:
    """将 datetime 转为整数 POSIX 时间戳（秒）。

    naive datetime 视为 UTC，aware datetime 转换为 UTC，二者结果一致。
    """
    return calendar.timegm(dt.utctimetuple())


def _expiry_from_claim(exp_value: int, now: datetime) -> datetime:
    """依据 ``now`` 的 tz 属性，将 ``exp`` 时间戳重建为可与 ``now`` 比较的 datetime。

    * ``now`` 为 naive -> 重建为 naive-UTC（去除 tzinfo）；
    * ``now`` 为 aware -> 重建为 aware-UTC。
    """
    aware = datetime.fromtimestamp(exp_value, tz=timezone.utc)
    if now.tzinfo is None:
        return aware.replace(tzinfo=None)
    return aware


# --------------------------------------------------------------------------- #
# 认证服务                                                                      #
# --------------------------------------------------------------------------- #


class AuthService:
    """登录与会话令牌校验服务。

    Args:
        repository: 用于按账号查找用户的仓储。通过构造注入，便于在测试中替换为
            指向内存 SQLite 的仓储或测试替身。
        secret_key: 可选的 JWT 签名密钥；缺省使用模块级 :data:`SECRET_KEY`。
        algorithm: 可选的签名算法；缺省使用模块级 :data:`ALGORITHM`。
    """

    def __init__(
        self,
        repository: Repository,
        *,
        secret_key: Optional[str] = None,
        algorithm: Optional[str] = None,
    ) -> None:
        self._repository = repository
        self._secret_key = secret_key if secret_key is not None else SECRET_KEY
        self._algorithm = algorithm if algorithm is not None else ALGORITHM

    @property
    def secret_key(self) -> str:
        return self._secret_key

    # ------------------------------------------------------------------ #
    # 登录（需求 1.1, 1.2, 1.3, 1.5, 1.6）                                  #
    # ------------------------------------------------------------------ #

    def login(
        self,
        account: str,
        password: str,
        now: datetime,
        *,
        user_agent: str = "",
    ) -> LoginResult:
        """校验凭据并在成功时签发会话令牌。

        处理顺序：

        1. 账号或密码为空（``validate_required``）-> ``MISSING_REQUIRED_FIELD``（需求 1.6）。
        2. 账号不存在 -> ``INVALID_CREDENTIALS``（需求 1.2）。
        3. 存储密码为空 -> ``PASSWORD_RESET_REQUIRED``（需求 1.5）。
        4. 提供的密码与存储密码不匹配 -> ``INVALID_CREDENTIALS``（需求 1.2）。
        5. 通过 -> 签发含 ``sub`` / ``role`` / ``iat`` / ``exp`` 的 JWT 并返回
           令牌与角色（需求 1.1, 1.3）。``exp`` = ``compute_token_expiry(now)``
           （即 ``now + 30min``）。

        失败时一律不返回令牌。
        """
        # 1) 必填字段缺失（账号 / 密码任一为空或纯空白）。
        if not validate_required(account) or not validate_required(password):
            return LoginResult.fail(ErrorCode.MISSING_REQUIRED_FIELD)

        # 2) 用户查找：账号不存在 -> 账号或密码错误。
        # 教职工入口只查询 admin / teacher，避免历史学生账号与同名教职工冲突。
        user = self._repository.get_user_by_account(
            account, roles=("admin", "teacher")
        )
        if user is None:
            return LoginResult.fail(ErrorCode.INVALID_CREDENTIALS)

        # 3) 存储密码为空 -> 需要重置密码（空密码用户禁止密码登录）。
        if not user.password:
            return LoginResult.fail(ErrorCode.PASSWORD_RESET_REQUIRED)

        # 4) 凭据匹配：Argon2id；历史明文仅兼容校验，不自动迁移。
        if not verify_password(password, user.password):
            return LoginResult.fail(ErrorCode.INVALID_CREDENTIALS)

        # 5) 签发令牌并持久化服务端会话。共享状态不可写时失败关闭，不发放
        # 无法撤销的令牌。
        try:
            token = self._issue_token(user, now, user_agent=user_agent)
        except SQLAlchemyError:
            return LoginResult.fail(ErrorCode.STORAGE_FAILED)
        return LoginResult.success(token=token, role=user.role)

    def login_student(
        self,
        school: str,
        student_id: str,
        password: str,
        now: datetime,
        *,
        user_agent: str = "",
    ) -> LoginResult:
        """学生登录：按「学校 + 学号 + 密码」校验并签发令牌。

        学号仅在同校内唯一，故需配合学校定位学生。处理顺序与 :meth:`login` 一致：
        必填校验 -> 定位学生 -> 空密码需重置 -> 凭据匹配 -> 签发令牌。
        """
        if (
            not validate_required(school)
            or not validate_required(student_id)
            or not validate_required(password)
        ):
            return LoginResult.fail(ErrorCode.MISSING_REQUIRED_FIELD)

        user = self._repository.get_student_by_school_and_id(school, student_id)
        if user is None or user.role != "student":
            return LoginResult.fail(ErrorCode.INVALID_CREDENTIALS)
        if not user.password:
            return LoginResult.fail(ErrorCode.PASSWORD_RESET_REQUIRED)
        if not verify_password(password, user.password):
            return LoginResult.fail(ErrorCode.INVALID_CREDENTIALS)

        try:
            token = self._issue_token(user, now, user_agent=user_agent)
        except SQLAlchemyError:
            return LoginResult.fail(ErrorCode.STORAGE_FAILED)
        return LoginResult.success(token=token, role=user.role)

    def credential_fingerprint(self, user) -> str:
        return credential_fingerprint(user, secret_key=self._secret_key)

    def issue_session_for_user(
        self,
        user,
        now: datetime,
        *,
        user_agent: str = "",
        commit: bool = True,
    ) -> str:
        """签发绑定服务端会话与当前凭据的 JWT。

        ``commit=False`` 只供调用方在自身数据库事务内使用（改密/换邮箱时与业务
        更新、旧会话撤销同事务提交）。
        """
        expiry = compute_token_expiry(now)
        session_id = SharedAuthState.new_session_id()
        credential = self.credential_fingerprint(user)
        claims = {
            "sub": user.id,
            "acct": user.account,
            "role": user.role,
            "sid": session_id,
            "cred": credential,
            "iat": _to_timestamp(now),
            "exp": _to_timestamp(expiry),
        }
        state = SharedAuthState(self._repository.session, secret_key=self._secret_key)
        if commit:
            with state.write_transaction():
                state.create_session(
                    session_id=session_id,
                    user_id=user.id,
                    now=to_epoch_seconds(now),
                    expires_at=to_epoch_seconds(expiry),
                    user_agent=user_agent,
                )
        else:
            state.create_session(
                session_id=session_id,
                user_id=user.id,
                now=to_epoch_seconds(now),
                expires_at=to_epoch_seconds(expiry),
                user_agent=user_agent,
            )
        return jwt.encode(claims, self._secret_key, algorithm=self._algorithm)

    def _issue_token(self, user, now: datetime, *, user_agent: str = "") -> str:
        return self.issue_session_for_user(user, now, user_agent=user_agent)

    def authenticate_token(
        self, result: TokenResult, now: datetime
    ) -> Optional[AuthenticatedUser]:
        """复核服务端会话、角色/账号、验证状态与当前凭据指纹。

        新令牌走一次 ``users LEFT JOIN ext_auth_sessions`` 查询，避免为会话额外增加
        一次 SQL。仅显式开启 ``AUTH_LEGACY_JWT_COMPAT`` 时才允许无 sid/cred 旧令牌。
        """
        if not result.ok or not result.user_id:
            return None
        if result.session_id is None or result.credential is None:
            if not result.legacy_compat or not _legacy_jwt_compat_enabled():
                return None
            user = self._repository.get_user(result.user_id)
            if user is None:
                return None
        else:
            state = SharedAuthState(
                self._repository.session, secret_key=self._secret_key
            )
            context = state.load_user_and_session(
                user_id=result.user_id,
                session_id=result.session_id,
                now=to_epoch_seconds(now),
            )
            if context is None:
                return None
            user = context.user
        if (
            not user.password
            or user.role not in {"admin", "teacher", "student"}
            or user.role != result.role
            or (result.account_claim_present and user.account != result.account)
        ):
            return None
        if result.credential is not None:
            current = self.credential_fingerprint(user)
            if not hmac.compare_digest(result.credential, current):
                return None
        return AuthenticatedUser(
            user=user,
            session_id=result.session_id,
            legacy_compat=result.session_id is None,
        )

    def consume_request_limit(
        self,
        *,
        scope: str,
        subject: str,
        now: datetime,
        limit: int,
        window_seconds: int,
        cooldown_seconds: int = 0,
    ) -> RateLimitDecision:
        state = SharedAuthState(self._repository.session, secret_key=self._secret_key)
        with state.write_transaction():
            return state.consume_rate_limit(
                scope=scope,
                subject=subject,
                now=to_epoch_seconds(now),
                limit=limit,
                window_seconds=window_seconds,
                cooldown_seconds=cooldown_seconds,
            )

    def revoke_session(self, *, user_id: str, session_id: str, now: datetime) -> bool:
        state = SharedAuthState(self._repository.session, secret_key=self._secret_key)
        with state.write_transaction():
            return state.revoke_session(
                user_id=user_id,
                session_id=session_id,
                now=to_epoch_seconds(now),
            )

    def list_sessions(self, *, user_id: str, now: datetime) -> list[SessionRow]:
        state = SharedAuthState(self._repository.session, secret_key=self._secret_key)
        return state.list_sessions(user_id=user_id, now=to_epoch_seconds(now))

    def revoke_other_sessions(
        self, *, user_id: str, keep_session_id: str, now: datetime
    ) -> int:
        state = SharedAuthState(self._repository.session, secret_key=self._secret_key)
        with state.write_transaction():
            return state.revoke_other_sessions(
                user_id=user_id,
                keep_session_id=keep_session_id,
                now=to_epoch_seconds(now),
            )

    # ------------------------------------------------------------------ #
    # 令牌校验（需求 1.3, 1.4）                                             #
    # ------------------------------------------------------------------ #

    def verify_token(self, token: Optional[str], now: datetime) -> TokenResult:
        """解析并校验会话令牌。

        * 令牌缺失（``None`` / 空 / 纯空白）、签名无效、结构无法解析 ->
          ``UNAUTHENTICATED``（需求 1.4）。
        * 已过期（``is_token_valid(expiry, now)`` 为假）-> ``UNAUTHENTICATED``（需求 1.4）。
        * 有效 -> 返回 ``(role, account)``（需求 1.3, 1.4）。

        过期判定不依赖 JWT 库的自动 ``exp`` 校验，而是关闭该校验后改用
        :func:`is_token_valid` 对照传入的 ``now`` 判断（确定性、可测试）。
        """
        if not isinstance(token, str) or token.strip() == "":
            return TokenResult.unauthenticated()

        try:
            claims = jwt.decode(
                token,
                self._secret_key,
                algorithms=[self._algorithm],
                # 关闭库内置的 exp 校验：过期由 is_token_valid + 注入的 now 判定。
                options={"verify_exp": False},
            )
        except JWTError:
            # 签名错误、结构损坏、算法不符等一律视为未认证。
            return TokenResult.unauthenticated()

        role = claims.get("role")
        user_id = claims.get("sub")
        account_claim = claims.get("acct")
        exp_value = claims.get("exp")
        session_id = claims.get("sid")
        credential = claims.get("cred")
        iat_value = claims.get("iat")

        # 必备声明缺失或类型异常 -> 视为无效令牌。
        if not isinstance(role, str) or not isinstance(user_id, str):
            return TokenResult.unauthenticated()
        account_claim_present = isinstance(account_claim, str)
        account = account_claim if account_claim_present else user_id
        if not isinstance(exp_value, (int, float)) or isinstance(exp_value, bool):
            return TokenResult.unauthenticated()

        expiry = _expiry_from_claim(int(exp_value), now)
        if not is_token_valid(expiry, now):
            return TokenResult.unauthenticated()

        if not isinstance(session_id, str) or not isinstance(credential, str):
            if not _legacy_jwt_compat_enabled():
                return TokenResult.unauthenticated()
            return TokenResult.success(
                role=role,
                account=account,
                user_id=user_id,
                account_claim_present=account_claim_present,
                legacy_compat=True,
            )
        if not session_id or not credential:
            return TokenResult.unauthenticated()
        return TokenResult.success(
            role=role,
            account=account,
            user_id=user_id,
            session_id=session_id,
            credential=credential,
            issued_at=(
                int(iat_value)
                if isinstance(iat_value, (int, float)) and not isinstance(iat_value, bool)
                else None
            ),
            account_claim_present=account_claim_present,
        )
