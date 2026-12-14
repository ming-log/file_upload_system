"""邮箱验证码服务。

生产接线使用共享数据库 TTL 状态：验证码与用户、目标邮箱、用途绑定，数据库只保存
HMAC 摘要；一次性消费、最多 5 次尝试、发送冷却和用户/IP 限频均跨实例生效。

``state=None`` 的内存实现仅为既有服务层单元测试兼容保留，应用依赖注入永远不会
使用它。应用路由始终注入 :class:`SharedAuthState`。
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, Optional

from app.services.shared_auth_state import (
    AUTH_CODE_KIND_EMAIL,
    CodeConsumption,
    RateLimitExceeded,
    SharedAuthState,
    to_epoch_seconds,
)

__all__ = [
    "EMAIL_CODE_TTL_SECONDS",
    "EMAIL_CODE_LENGTH",
    "EMAIL_PURPOSE_CHANGE",
    "EMAIL_PURPOSE_VERIFY",
    "EMAIL_SEND_COOLDOWN_SECONDS",
    "EmailVerificationService",
    "MAX_ATTEMPTS",
    "VerificationContext",
]

EMAIL_CODE_TTL_SECONDS: int = 600
EMAIL_CODE_LENGTH: int = 6
MAX_ATTEMPTS: int = 5
EMAIL_SEND_COOLDOWN_SECONDS: int = 60
EMAIL_SEND_USER_LIMIT: int = 5
EMAIL_SEND_USER_WINDOW_SECONDS: int = 3600
EMAIL_SEND_IP_LIMIT: int = 20
EMAIL_SEND_IP_WINDOW_SECONDS: int = 3600
EMAIL_VERIFY_LIMIT: int = 20
EMAIL_VERIFY_WINDOW_SECONDS: int = 900

EMAIL_PURPOSE_CHANGE = "email_change"
EMAIL_PURPOSE_VERIFY = "password_change"


@dataclass(frozen=True)
class VerificationContext:
    email: str
    purpose: str


@dataclass
class _Code:
    code: str
    expires_at: float
    email: str = ""
    purpose: str = EMAIL_PURPOSE_VERIFY
    attempts: int = field(default=0)


def _random_code(length: int) -> str:
    return "".join(secrets.choice("0123456789") for _ in range(length))


class EmailVerificationService:
    """共享验证码生成、校验、冷却与一次性消费。"""

    def __init__(
        self,
        state: Optional[SharedAuthState] = None,
        *,
        ttl_seconds: int = EMAIL_CODE_TTL_SECONDS,
        length: int = EMAIL_CODE_LENGTH,
    ) -> None:
        self.state = state
        self.ttl_seconds = ttl_seconds
        self.length = length
        self._store: Dict[str, _Code] = {}

    def _memory_now(self) -> float:
        return time.time()

    def _current_seconds(self, now: Optional[float]) -> float:
        if now is not None:
            return now
        if self.state is not None:
            return to_epoch_seconds(datetime.now().astimezone())
        return self._memory_now()

    def generate(
        self,
        key: str,
        now: Optional[float] = None,
        *,
        email: str = "",
        purpose: str = EMAIL_PURPOSE_VERIFY,
        rate_identity: Optional[str] = None,
        enforce_limits: bool = False,
    ) -> str:
        """生成 6 位验证码；共享模式会覆盖同用户旧码并执行冷却/限频。"""
        current = self._current_seconds(now)
        code = _random_code(self.length)
        bound_email = email.strip().lower()

        if self.state is None:
            self._store[key] = _Code(
                code=code,
                expires_at=current + self.ttl_seconds,
                email=bound_email,
                purpose=purpose,
            )
            return code

        denial: Optional[RateLimitExceeded] = None
        with self.state.write_transaction():
            if enforce_limits:
                user_decision = self.state.consume_rate_limit(
                    scope="email_send_user",
                    subject=key,
                    now=current,
                    limit=EMAIL_SEND_USER_LIMIT,
                    window_seconds=EMAIL_SEND_USER_WINDOW_SECONDS,
                    cooldown_seconds=EMAIL_SEND_COOLDOWN_SECONDS,
                )
                if not user_decision.allowed:
                    denial = RateLimitExceeded(
                        user_decision.retry_after_seconds,
                        "验证码发送过于频繁，请稍后再试",
                    )
                elif rate_identity:
                    ip_decision = self.state.consume_rate_limit(
                        scope="email_send_ip",
                        subject=rate_identity,
                        now=current,
                        limit=EMAIL_SEND_IP_LIMIT,
                        window_seconds=EMAIL_SEND_IP_WINDOW_SECONDS,
                    )
                    if not ip_decision.allowed:
                        denial = RateLimitExceeded(
                            ip_decision.retry_after_seconds,
                            "当前网络请求验证码过于频繁，请稍后再试",
                        )
            if denial is None:
                self.state.put_code(
                    kind=AUTH_CODE_KIND_EMAIL,
                    owner_key=key,
                    secret=code,
                    now=current,
                    ttl_seconds=self.ttl_seconds,
                    email=bound_email,
                    purpose=purpose,
                )
        if denial is not None:
            raise denial
        return code

    def discard(self, key: str) -> None:
        if self.state is None:
            self._store.pop(key, None)
            return
        with self.state.write_transaction():
            self.state.discard_code(kind=AUTH_CODE_KIND_EMAIL, owner_key=key)

    def consume_result(
        self,
        key: str,
        code: Optional[str],
        now: Optional[float] = None,
        *,
        email: Optional[str] = None,
        purpose: Optional[str] = None,
        rate_identity: Optional[str] = None,
        enforce_limits: bool = False,
    ) -> CodeConsumption:
        if not code:
            return CodeConsumption(ok=False, reason="missing")
        current = self._current_seconds(now)
        if self.state is None:
            entry = self._store.get(key)
            if entry is None:
                return CodeConsumption(ok=False, reason="missing")
            if entry.expires_at <= current:
                self._store.pop(key, None)
                return CodeConsumption(ok=False, reason="expired")
            entry.attempts += 1
            remaining = max(0, MAX_ATTEMPTS - entry.attempts)
            if entry.attempts > MAX_ATTEMPTS:
                self._store.pop(key, None)
                return CodeConsumption(ok=False, reason="attempts_exhausted")
            if not secrets.compare_digest(entry.code, code.strip()):
                return CodeConsumption(ok=False, reason="mismatch", attempts_remaining=remaining)
            if email is not None and entry.email != email.strip().lower():
                return CodeConsumption(ok=False, reason="binding_mismatch", attempts_remaining=remaining)
            if purpose is not None and entry.purpose != purpose:
                return CodeConsumption(ok=False, reason="binding_mismatch", attempts_remaining=remaining)
            self._store.pop(key, None)
            return CodeConsumption(
                ok=True,
                reason="ok",
                email=entry.email,
                purpose=entry.purpose,
                attempts_remaining=remaining,
            )

        denial: Optional[RateLimitExceeded] = None
        with self.state.write_transaction():
            if enforce_limits:
                decision = self.state.consume_rate_limit(
                    scope="email_verify",
                    subject=f"{key}|{rate_identity or ''}",
                    now=current,
                    limit=EMAIL_VERIFY_LIMIT,
                    window_seconds=EMAIL_VERIFY_WINDOW_SECONDS,
                )
                if not decision.allowed:
                    denial = RateLimitExceeded(
                        decision.retry_after_seconds,
                        "验证码校验请求过于频繁，请稍后再试",
                    )
            if denial is None:
                result = self.state.consume_code(
                    kind=AUTH_CODE_KIND_EMAIL,
                    owner_key=key,
                    secret=code.strip(),
                    now=current,
                    max_attempts=MAX_ATTEMPTS,
                    email=email,
                    purpose=purpose,
                )
            else:
                result = CodeConsumption(ok=False, reason="rate_limited")
        if denial is not None:
            raise denial
        return result

    def consume(
        self,
        key: str,
        code: Optional[str],
        now: Optional[float] = None,
        *,
        email: Optional[str] = None,
        purpose: Optional[str] = None,
        rate_identity: Optional[str] = None,
        enforce_limits: bool = False,
    ) -> Optional[VerificationContext]:
        result = self.consume_result(
            key,
            code,
            now,
            email=email,
            purpose=purpose,
            rate_identity=rate_identity,
            enforce_limits=enforce_limits,
        )
        if not result.ok:
            return None
        return VerificationContext(email=result.email, purpose=result.purpose)

    def verify(
        self,
        key: str,
        code: Optional[str],
        now: Optional[float] = None,
        *,
        email: Optional[str] = None,
        purpose: Optional[str] = None,
        rate_identity: Optional[str] = None,
        enforce_limits: bool = False,
    ) -> bool:
        return self.consume(
            key,
            code,
            now,
            email=email,
            purpose=purpose,
            rate_identity=rate_identity,
            enforce_limits=enforce_limits,
        ) is not None
