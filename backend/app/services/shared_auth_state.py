"""跨实例共享的认证扩展状态（验证码、限流与服务端会话）。

本模块只使用 SQLAlchemy Core，并通过请求现有 ``Session`` 的同一数据库读写，因此
SQLite（文件库）和 PostgreSQL 都可工作。扩展表带 ``ext_auth_`` 前缀，并在第一次
使用认证扩展功能时以 ``CREATE TABLE/INDEX IF NOT EXISTS`` 惰性创建，不修改业务表，
也不在应用导入或启动时执行迁移。

安全约束：

* 图形/邮箱验证码只保存带服务端密钥的 HMAC-SHA256 摘要，绝不保存明文；
* 消费使用带版本（尝试次数）与摘要条件的单行 ``UPDATE``，并发请求至多一个成功；
* 限流窗口、发送冷却和会话撤销都在数据库中，不依赖进程内字典；
* 过期清理只触碰 ``ext_auth_*`` 表。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime

from typing import Any, Optional

from sqlalchemy import (
    Column,
    Float,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    and_,
    delete,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateIndex, CreateTable

from app.models import User

__all__ = [
    "AUTH_CODE_KIND_CAPTCHA",
    "AUTH_CODE_KIND_EMAIL",
    "CodeConsumption",
    "RateLimitExceeded",
    "RateLimitDecision",
    "SessionRow",
    "SharedAuthState",
    "to_epoch_seconds",
]


AUTH_CODE_KIND_CAPTCHA = "captcha"
AUTH_CODE_KIND_EMAIL = "email_code"

# 表名有意使用扩展前缀，避免与业务模型及未来迁移命名冲突。
metadata = MetaData()

_auth_codes = Table(
    "ext_auth_codes",
    metadata,
    Column("kind", String(24), primary_key=True),
    Column("owner_key", String(160), primary_key=True),
    Column("secret_hash", String(128), nullable=False),
    Column("email", String(254), nullable=False, default=""),
    Column("purpose", String(32), nullable=False, default=""),
    Column("issued_at", Float, nullable=False),
    Column("expires_at", Float, nullable=False),
    Column("attempts", Integer, nullable=False, default=0),
    Column("consumed_at", Float, nullable=True),
)

_auth_rate_windows = Table(
    "ext_auth_rate_windows",
    metadata,
    Column("bucket_key", String(128), primary_key=True),
    Column("request_count", Integer, nullable=False),
    Column("expires_at", Float, nullable=False),
)

_auth_cooldowns = Table(
    "ext_auth_cooldowns",
    metadata,
    Column("bucket_key", String(128), primary_key=True),
    Column("expires_at", Float, nullable=False),
)

_auth_sessions = Table(
    "ext_auth_sessions",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("user_id", String(36), nullable=False),
    Column("created_at", Float, nullable=False),
    Column("expires_at", Float, nullable=False),
    Column("revoked_at", Float, nullable=True),
    Column("user_agent", String(512), nullable=False, default=""),
)

_auth_user_security = Table(
    "ext_auth_user_security",
    metadata,
    Column("user_id", String(36), primary_key=True),
    Column("revoked_before", Float, nullable=False, default=0.0),
    Column("revision", Integer, nullable=False, default=0),
)

Index("ix_ext_auth_codes_expires", _auth_codes.c.expires_at)
Index("ix_ext_auth_rate_expires", _auth_rate_windows.c.expires_at)
Index("ix_ext_auth_cooldowns_expires", _auth_cooldowns.c.expires_at)
Index("ix_ext_auth_sessions_user", _auth_sessions.c.user_id)
Index("ix_ext_auth_sessions_expires", _auth_sessions.c.expires_at)

_TABLES = (
    _auth_codes,
    _auth_rate_windows,
    _auth_cooldowns,
    _auth_sessions,
    _auth_user_security,
)
_ensured_engines: weakref.WeakSet[Engine] = weakref.WeakSet()
_ensure_lock = threading.Lock()


def to_epoch_seconds(value: datetime) -> float:
    """把业务 datetime 转为稳定 POSIX 秒；naive 值按 UTC 解释以兼容既有测试。

    生产请求使用 aware 的北京时间。naive 只出现在单元测试或旧调用中，统一按 UTC
    解释可避免宿主机时区影响。
    """
    if value.tzinfo is None:
        return float((value - datetime(1970, 1, 1)).total_seconds())
    return value.timestamp()


class RateLimitExceeded(Exception):
    """共享限流或发送冷却拒绝；由路由映射为 429。"""

    def __init__(self, retry_after_seconds: int, message: str = "操作过于频繁，请稍后再试") -> None:
        super().__init__(message)
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        self.message = message


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    retry_after_seconds: int = 0
    remaining: int = 0


@dataclass(frozen=True)
class CodeConsumption:
    ok: bool
    reason: str
    email: str = ""
    purpose: str = ""
    attempts_remaining: int = 0


@dataclass(frozen=True)
class SessionRow:
    id: str
    user_id: str
    created_at: float
    expires_at: float
    revoked_at: Optional[float]
    user_agent: str


@dataclass(frozen=True)
class AuthContext:
    user: User
    session: Optional[SessionRow]
    revoked_before: float


class SharedAuthState:
    """基于当前数据库会话的共享 TTL 状态实现。"""

    def __init__(self, session: Session, *, secret_key: Optional[str] = None) -> None:
        self._session = session
        resolved_secret = secret_key or os.getenv(
            "AUTH_SECRET_KEY", "dev-insecure-secret-change-me"
        )
        self._secret_key = resolved_secret.encode("utf-8")

    @property
    def session(self) -> Session:
        return self._session

    @contextmanager
    def write_transaction(self) -> Iterator[None]:
        """提交一次共享状态写入，失败回滚。调用方应确保没有待提交业务写。"""
        try:
            yield
            self._session.commit()
        except Exception:
            self._session.rollback()
            raise

    def ensure_schema(self) -> None:
        """显式创建扩展表（供运维预检/迁移调用，也可由首次认证操作惰性触发）。"""
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        bind = self._session.get_bind()
        engine = bind.engine if isinstance(bind, Connection) else bind
        if not isinstance(engine, Engine):  # pragma: no cover - 非 Engine 绑定
            raise RuntimeError("共享认证状态需要绑定 Engine 的 SQLAlchemy Session")
        if engine in _ensured_engines:
            return
        with _ensure_lock:
            if engine in _ensured_engines:
                return
            # IF NOT EXISTS 允许两个独立进程同时进行第一次认证请求而不因建表竞争失败。
            with engine.begin() as connection:
                for table in _TABLES:
                    connection.execute(CreateTable(table, if_not_exists=True))
                for table in _TABLES:
                    for index in table.indexes:
                        connection.execute(CreateIndex(index, if_not_exists=True))
            _ensured_engines.add(engine)

    def _digest(self, kind: str, owner_key: str, secret: str) -> str:
        message = f"{kind}\x00{owner_key}\x00{secret}".encode("utf-8")
        return hmac.new(self._secret_key, message, hashlib.sha256).hexdigest()

    def _bucket_key(self, scope: str, subject: str) -> str:
        # 身份可能是 IP、账号或复合值；落库只保存不可逆摘要。
        raw = f"{scope}\x00{subject}".encode("utf-8")
        return hmac.new(self._secret_key, raw, hashlib.sha256).hexdigest()

    def _purge(self, now: float) -> None:
        self._session.execute(delete(_auth_codes).where(_auth_codes.c.expires_at <= now))
        self._session.execute(
            delete(_auth_rate_windows).where(_auth_rate_windows.c.expires_at <= now)
        )
        self._session.execute(
            delete(_auth_cooldowns).where(_auth_cooldowns.c.expires_at <= now)
        )
        # 保留已撤销会话的短期审计记录，避免扩展表无限增长。
        self._session.execute(
            delete(_auth_sessions).where(
                _auth_sessions.c.expires_at <= now - 7 * 24 * 3600
            )
        )

    def put_code(
        self,
        *,
        kind: str,
        owner_key: str,
        secret: str,
        now: float,
        ttl_seconds: int,
        email: str = "",
        purpose: str = "",
    ) -> None:
        self._ensure_schema()
        self._purge(now)
        self._session.execute(
            delete(_auth_codes).where(
                _auth_codes.c.kind == kind,
                _auth_codes.c.owner_key == owner_key,
            )
        )
        self._session.execute(
            _auth_codes.insert().values(
                kind=kind,
                owner_key=owner_key,
                secret_hash=self._digest(kind, owner_key, secret),
                email=email.strip().lower(),
                purpose=purpose,
                issued_at=now,
                expires_at=now + ttl_seconds,
                attempts=0,
                consumed_at=None,
            )
        )

    def discard_code(self, *, kind: str, owner_key: str) -> None:
        self._ensure_schema()
        self._session.execute(
            delete(_auth_codes).where(
                _auth_codes.c.kind == kind,
                _auth_codes.c.owner_key == owner_key,
            )
        )

    def consume_code(
        self,
        *,
        kind: str,
        owner_key: str,
        secret: str,
        now: float,
        max_attempts: int,
        email: Optional[str] = None,
        purpose: Optional[str] = None,
    ) -> CodeConsumption:
        self._ensure_schema()
        row = self._session.execute(
            select(
                _auth_codes.c.secret_hash,
                _auth_codes.c.email,
                _auth_codes.c.purpose,
                _auth_codes.c.expires_at,
                _auth_codes.c.attempts,
                _auth_codes.c.consumed_at,
            ).where(
                _auth_codes.c.kind == kind,
                _auth_codes.c.owner_key == owner_key,
            )
        ).first()
        if row is None:
            return CodeConsumption(ok=False, reason="missing")
        if row.consumed_at is not None:
            return CodeConsumption(ok=False, reason="used")
        if float(row.expires_at) <= now:
            self._session.execute(
                delete(_auth_codes).where(
                    _auth_codes.c.kind == kind,
                    _auth_codes.c.owner_key == owner_key,
                )
            )
            return CodeConsumption(ok=False, reason="expired")

        expected_digest = self._digest(kind, owner_key, secret)
        digest_ok = hmac.compare_digest(str(row.secret_hash), expected_digest)
        binding_ok = (
            (email is None or str(row.email) == email.strip().lower())
            and (purpose is None or str(row.purpose) == purpose)
        )
        attempts_before = int(row.attempts)

        if digest_ok and binding_ok:
            result = self._session.execute(
                update(_auth_codes)
                .where(
                    _auth_codes.c.kind == kind,
                    _auth_codes.c.owner_key == owner_key,
                    _auth_codes.c.consumed_at.is_(None),
                    _auth_codes.c.attempts == attempts_before,
                    _auth_codes.c.secret_hash == str(row.secret_hash),
                    _auth_codes.c.expires_at > now,
                )
                .values(consumed_at=now, attempts=attempts_before + 1)
            )
            if result.rowcount == 1:
                return CodeConsumption(
                    ok=True,
                    reason="ok",
                    email=str(row.email),
                    purpose=str(row.purpose),
                    attempts_remaining=max(0, max_attempts - attempts_before - 1),
                )
            return CodeConsumption(ok=False, reason="race_lost")

        next_attempts = attempts_before + 1
        result = self._session.execute(
            update(_auth_codes)
            .where(
                _auth_codes.c.kind == kind,
                _auth_codes.c.owner_key == owner_key,
                _auth_codes.c.consumed_at.is_(None),
                _auth_codes.c.attempts == attempts_before,
                _auth_codes.c.expires_at > now,
            )
            .values(
                attempts=next_attempts,
                consumed_at=now if next_attempts >= max_attempts else None,
            )
        )
        remaining = max(0, max_attempts - next_attempts)
        if result.rowcount != 1:
            return CodeConsumption(ok=False, reason="race_lost")
        reason = "binding_mismatch" if digest_ok and not binding_ok else "mismatch"
        if remaining == 0:
            reason = "attempts_exhausted"
        return CodeConsumption(ok=False, reason=reason, attempts_remaining=remaining)

    def consume_rate_limit(
        self,
        *,
        scope: str,
        subject: str,
        now: float,
        limit: int,
        window_seconds: int,
        cooldown_seconds: int = 0,
    ) -> RateLimitDecision:
        self._ensure_schema()
        self._purge(now)
        if cooldown_seconds > 0:
            cooldown_key = self._bucket_key(f"{scope}:cooldown", subject)
            self._session.execute(
                delete(_auth_cooldowns).where(
                    _auth_cooldowns.c.bucket_key == cooldown_key,
                    _auth_cooldowns.c.expires_at <= now,
                )
            )
            result = self._session.execute(
                self._insert_do_nothing(
                    _auth_cooldowns,
                    bucket_key=cooldown_key,
                    expires_at=now + cooldown_seconds,
                )
            )
            if result.rowcount == 0:
                until = self._session.scalar(
                    select(_auth_cooldowns.c.expires_at).where(
                        _auth_cooldowns.c.bucket_key == cooldown_key
                    )
                )
                retry = max(1, int((float(until or now) - now) + 0.999))
                return RateLimitDecision(False, retry_after_seconds=retry)

        window_number = int(now // window_seconds)
        window_key = self._bucket_key(
            f"{scope}:window:{window_number}", subject
        )
        window_end = (window_number + 1) * window_seconds
        insert_stmt = self._insert_increment(
            _auth_rate_windows,
            bucket_key=window_key,
            expires_at=window_end + window_seconds,
        )
        self._session.execute(insert_stmt)
        count = int(
            self._session.scalar(
                select(_auth_rate_windows.c.request_count).where(
                    _auth_rate_windows.c.bucket_key == window_key
                )
            )
            or 0
        )
        remaining = max(0, limit - count)
        if count > limit:
            return RateLimitDecision(
                False,
                retry_after_seconds=max(1, int(window_end - now + 0.999)),
                remaining=0,
            )
        return RateLimitDecision(True, remaining=remaining)

    def _insert_do_nothing(self, table: Table, **values: Any):
        dialect = self._session.get_bind().dialect.name
        if dialect == "sqlite":
            return sqlite_insert(table).values(**values).on_conflict_do_nothing(
                index_elements=["bucket_key"]
            )
        if dialect == "postgresql":
            return postgresql_insert(table).values(**values).on_conflict_do_nothing(
                index_elements=["bucket_key"]
            )
        return table.insert().prefix_with("IGNORE")

    def _insert_increment(self, table: Table, *, bucket_key: str, expires_at: float):
        dialect = self._session.get_bind().dialect.name
        if dialect == "sqlite":
            stmt = sqlite_insert(table).values(
                bucket_key=bucket_key, request_count=1, expires_at=expires_at
            )
            return stmt.on_conflict_do_update(
                index_elements=["bucket_key"],
                set_={"request_count": table.c.request_count + 1},
            )
        if dialect == "postgresql":
            stmt = postgresql_insert(table).values(
                bucket_key=bucket_key, request_count=1, expires_at=expires_at
            )
            return stmt.on_conflict_do_update(
                index_elements=["bucket_key"],
                set_={"request_count": table.c.request_count + 1},
            )
        # 兼容其它方言的保守回退；SQLite/PostgreSQL 始终走上面的原子分支。
        return table.insert().values(
            bucket_key=bucket_key, request_count=1, expires_at=expires_at
        )

    @staticmethod
    def new_session_id() -> str:
        return secrets.token_urlsafe(24)

    def create_session(
        self,
        *,
        session_id: str,
        user_id: str,
        now: float,
        expires_at: float,
        user_agent: str = "",
    ) -> None:
        self._ensure_schema()
        self._purge(now)
        existing = self._session.scalar(
            select(_auth_sessions.c.id).where(_auth_sessions.c.id == session_id)
        )
        if existing is not None:  # pragma: no cover - token_urlsafe 碰撞概率可忽略
            raise IntegrityError("session id collision", None, Exception())
        self._session.execute(
            _auth_sessions.insert().values(
                id=session_id,
                user_id=user_id,
                created_at=now,
                expires_at=expires_at,
                revoked_at=None,
                user_agent=user_agent[:512],
            )
        )

    def load_user_and_session(
        self, *, user_id: str, session_id: str, now: float
    ) -> Optional[AuthContext]:
        self._ensure_schema()
        row = self._session.execute(
            select(
                User,
                _auth_sessions.c.id,
                _auth_sessions.c.user_id,
                _auth_sessions.c.created_at,
                _auth_sessions.c.expires_at,
                _auth_sessions.c.revoked_at,
                _auth_sessions.c.user_agent,
                _auth_user_security.c.revoked_before,
            )
            .outerjoin(
                _auth_sessions,
                and_(
                    _auth_sessions.c.id == session_id,
                    _auth_sessions.c.user_id == User.id,
                ),
            )
            .outerjoin(
                _auth_user_security,
                _auth_user_security.c.user_id == User.id,
            )
            .where(User.id == user_id)
            .limit(1)
        ).first()
        if row is None:
            return None
        user = row[0]
        if row[1] is None:
            return None
        session_row = SessionRow(
            id=str(row[1]),
            user_id=str(row[2]),
            created_at=float(row[3]),
            expires_at=float(row[4]),
            revoked_at=(float(row[5]) if row[5] is not None else None),
            user_agent=str(row[6] or ""),
        )
        if session_row.revoked_at is not None or session_row.expires_at <= now:
            return None
        return AuthContext(
            user=user,
            session=session_row,
            revoked_before=float(row[7] or 0.0),
        )

    def revoke_session(
        self, *, user_id: str, session_id: str, now: float
    ) -> bool:
        self._ensure_schema()
        result = self._session.execute(
            update(_auth_sessions)
            .where(
                _auth_sessions.c.id == session_id,
                _auth_sessions.c.user_id == user_id,
                _auth_sessions.c.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )
        return result.rowcount == 1

    def revoke_other_sessions(
        self, *, user_id: str, keep_session_id: str, now: float
    ) -> int:
        self._ensure_schema()
        result = self._session.execute(
            update(_auth_sessions)
            .where(
                _auth_sessions.c.user_id == user_id,
                _auth_sessions.c.id != keep_session_id,
                _auth_sessions.c.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )
        return int(result.rowcount or 0)

    def revoke_all_sessions(
        self, *, user_id: str, now: float, advance_watermark: bool = True
    ) -> int:
        self._ensure_schema()
        result = self._session.execute(
            update(_auth_sessions)
            .where(
                _auth_sessions.c.user_id == user_id,
                _auth_sessions.c.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )
        if advance_watermark:
            existing = self._session.scalar(
                select(_auth_user_security.c.user_id).where(
                    _auth_user_security.c.user_id == user_id
                )
            )
            if existing is None:
                self._session.execute(
                    _auth_user_security.insert().values(
                        user_id=user_id, revoked_before=now, revision=1
                    )
                )
            else:
                self._session.execute(
                    update(_auth_user_security)
                    .where(_auth_user_security.c.user_id == user_id)
                    .values(revoked_before=now, revision=_auth_user_security.c.revision + 1)
                )
        return int(result.rowcount or 0)

    def list_sessions(
        self, *, user_id: str, now: float
    ) -> list[SessionRow]:
        self._ensure_schema()
        rows = self._session.execute(
            select(
                _auth_sessions.c.id,
                _auth_sessions.c.user_id,
                _auth_sessions.c.created_at,
                _auth_sessions.c.expires_at,
                _auth_sessions.c.revoked_at,
                _auth_sessions.c.user_agent,
            )
            .where(
                _auth_sessions.c.user_id == user_id,
                _auth_sessions.c.revoked_at.is_(None),
                _auth_sessions.c.expires_at > now,
            )
            .order_by(_auth_sessions.c.created_at.desc(), _auth_sessions.c.id)
        ).all()
        return [
            SessionRow(
                id=str(row[0]),
                user_id=str(row[1]),
                created_at=float(row[2]),
                expires_at=float(row[3]),
                revoked_at=(float(row[4]) if row[4] is not None else None),
                user_agent=str(row[5] or ""),
            )
            for row in rows
        ]

    def session_exists(self, *, user_id: str, session_id: str) -> bool:
        self._ensure_schema()
        return (
            self._session.scalar(
                select(_auth_sessions.c.id).where(
                    _auth_sessions.c.id == session_id,
                    _auth_sessions.c.user_id == user_id,
                ).limit(1)
            )
            is not None
        )
