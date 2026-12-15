"""单个作业附件的一次性短时下载凭据。

签发响应只返回同源 URL；数据库仅保存 32 字节随机凭据的 SHA-256 摘要以及本次授权的
用户、会话、提交、附件和当前凭据快照。兑换时必须重新校验服务端会话与当前权限，再
通过带 ``used_at IS NULL`` 和 ``expires_at > now`` 条件的单行更新原子核销。事务提交
后调用方才会打开对象流，因此慢速下载不会占用数据库连接。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Mapping, Optional

from fastapi import HTTPException
from sqlalchemy import delete, inspect, select, update
from sqlalchemy.exc import SQLAlchemyError

from app.api.access import require_accessible_submission
from app.api.deps import CurrentUser
from app.core.clock import CHINA_TZ, now_cn, to_naive_cn
from app.models import (
    ArchiveDownloadToken,
    AssignmentArchive,
    Submission,
    SubmissionDownloadToken,
)
from app.repository import Repository
from app.services.auth_service import SECRET_KEY, credential_fingerprint
from app.services.shared_auth_state import SharedAuthState, to_epoch_seconds

__all__ = [
    "ArchiveDownload",
    "ArchiveDownloadError",
    "SubmissionDownload",
    "SubmissionDownloadError",
    "cleanup_expired_archive_download_tokens",
    "cleanup_expired_download_tokens",
    "create_archive_download_token",
    "create_download_token",
    "ensure_legacy_attachment_available",
    "find_submission_attachment",
    "resolve_archive_download_token",
    "resolve_download_token",
    "start_archive_download_lease",
    "finish_archive_download_lease",
]

logger = logging.getLogger(__name__)
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_AUTH_SNAPSHOT_VERSION = "submission-download-v1"


class SubmissionDownloadError(Exception):
    """可稳定映射为 API 错误的附件下载失败。"""

    def __init__(self, code: str, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class SubmissionDownload:
    submission_id: str
    storage_id: str
    filename: str
    expected_size: Optional[int]
    expires_at: datetime


@dataclass(frozen=True)
class ArchiveDownload:
    archive_id: str
    token_hash: str
    storage_id: str
    filename: str
    expected_size: Optional[int]
    expires_at: datetime


class ArchiveDownloadError(Exception):
    """Stable API error for whole-assignment archive downloads."""

    def __init__(self, code: str, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


def find_submission_attachment(
    submission: Submission, storage_id: str
) -> Optional[dict[str, Any]]:
    """只返回当前提交 ``files`` 中 storageId 精确匹配的附件元数据。"""

    files = submission.files if isinstance(submission.files, list) else []
    for item in files:
        if not isinstance(item, Mapping):
            continue
        if item.get("storageId") == storage_id:
            return dict(item)
    return None


def ensure_legacy_attachment_available(
    repository: Repository, submission: Submission
) -> None:
    """Close legacy attachment channels after a formal archive exists."""

    if repository.published_archive_for_assignment(submission.assignment_id) is not None:
        raise SubmissionDownloadError(
            "ASSIGNMENT_ARCHIVED",
            "该作业已归档，请通过整班归档包下载",
            status_code=410,
        )


def _authorize_archive_access(
    repository: Repository,
    archive: AssignmentArchive,
    current: CurrentUser,
    *,
    now: datetime,
) -> None:
    if (
        archive.status != "ready"
        or archive.archived_at is None
        or not archive.storage_id
        or archive.status in {"deleting", "deleted"}
    ):
        raise ArchiveDownloadError(
            "ARCHIVE_NOT_READY",
            "归档文件尚未就绪或已不可下载",
            status_code=409,
        )

    if current.role == "admin":
        return
    if current.role != "teacher":
        raise ArchiveDownloadError(
            "ARCHIVE_FORBIDDEN", "当前账号无权下载整班归档包", status_code=403
        )

    course = repository.get_course(archive.course_id)
    if course is None or course.teacher_id != current.user_id:
        raise ArchiveDownloadError(
            "ARCHIVE_FORBIDDEN",
            "当前账号已不再负责该课程，无权下载归档包",
            status_code=403,
        )
    expires_at = archive.teacher_expires_at
    if expires_at is None or to_naive_cn(now) >= expires_at:
        raise ArchiveDownloadError(
            "ARCHIVE_TEACHER_EXPIRED",
            "教师下载归档包的权限已到期，请联系管理员",
            status_code=410,
        )


def _archive_token_hash(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_archive_download_token(
    repository: Repository,
    current: CurrentUser,
    archive_id: str,
    *,
    now: Optional[datetime] = None,
    ttl_seconds: Optional[int] = None,
) -> tuple[str, datetime]:
    """Issue a one-time URL credential bound to the current server session.

    The archive row remains locked through permission recheck and credential
    insertion.  This prevents an administrator delete transition from racing a
    freshly minted teacher link.
    """

    if not current.session_id:
        raise ArchiveDownloadError(
            "ARCHIVE_DOWNLOAD_RELOGIN_REQUIRED",
            "当前登录凭据不支持一次性下载，请重新登录后再试",
            status_code=401,
        )
    aware_now = now or now_cn()
    stored_now = to_naive_cn(aware_now)
    try:
        _prepare_session(repository)
        # Authentication normally leaves a read transaction open.  End it so
        # PostgreSQL uses a clean row-lock transaction and SQLite serializes the
        # following credential write after DELETE/retry transitions.
        if repository.session.in_transaction():
            repository.session.commit()
        with repository.transaction():
            archive = repository.session.scalar(
                select(AssignmentArchive)
                .where(AssignmentArchive.id == archive_id)
                .with_for_update()
            )
            if archive is None:
                raise ArchiveDownloadError(
                    "ARCHIVE_NOT_FOUND", "归档记录不存在", status_code=404
                )
            owner = repository.get_user(current.user_id)
            if owner is None:
                raise ArchiveDownloadError(
                    "ARCHIVE_DOWNLOAD_FORBIDDEN",
                    "当前账号已失效，请重新登录",
                    status_code=403,
                )
            _authorize_archive_access(repository, archive, current, now=aware_now)
            ttl = int(
                ttl_seconds
                if ttl_seconds is not None
                else _env_int("ARCHIVE_DOWNLOAD_TOKEN_SECONDS", 120)
            )
            expires_at = stored_now + timedelta(seconds=max(1, ttl))
            if current.role == "teacher" and archive.teacher_expires_at is not None:
                expires_at = min(expires_at, archive.teacher_expires_at)
            raw_token = secrets.token_urlsafe(32)
            token_hash = _archive_token_hash(raw_token)
            repository.session.execute(
                delete(ArchiveDownloadToken).where(
                    ArchiveDownloadToken.owner_id == current.user_id,
                    ArchiveDownloadToken.expires_at <= stored_now,
                )
            )
            repository.session.add(
                ArchiveDownloadToken(
                    token_hash=token_hash,
                    archive_id=archive.id,
                    owner_id=current.user_id,
                    session_id=str(current.session_id),
                    created_at=stored_now,
                    expires_at=expires_at,
                    used_at=None,
                    auth_snapshot=_auth_snapshot(owner, str(current.session_id)),
                )
            )
    except ArchiveDownloadError:
        repository.session.rollback()
        raise
    except SQLAlchemyError as exc:
        repository.session.rollback()
        logger.error(
            "签发归档下载凭据失败：kind=%s", type(exc).__name__
        )
        raise ArchiveDownloadError(
            "ARCHIVE_DOWNLOAD_UNAVAILABLE",
            "暂时无法准备下载，请稍后重试",
            status_code=503,
        ) from exc
    return raw_token, expires_at


def resolve_archive_download_token(
    repository: Repository,
    raw_token: str,
    *,
    now: Optional[datetime] = None,
    consume: bool = True,
) -> ArchiveDownload:
    """Recheck session, current teacher ownership and expiry, then consume."""

    if not _TOKEN_RE.fullmatch(raw_token or ""):
        raise ArchiveDownloadError(
            "ARCHIVE_DOWNLOAD_INVALID", "下载凭据无效", status_code=404
        )
    aware_now = now or now_cn()
    stored_now = to_naive_cn(aware_now)
    token_hash = _archive_token_hash(raw_token)
    session = repository.session
    try:
        _prepare_session(repository)
        token = session.get(ArchiveDownloadToken, token_hash)
        if token is None:
            raise ArchiveDownloadError(
                "ARCHIVE_DOWNLOAD_INVALID", "下载凭据无效", status_code=404
            )
        if token.used_at is not None:
            raise ArchiveDownloadError(
                "ARCHIVE_DOWNLOAD_USED", "下载凭据已使用", status_code=410
            )
        if token.expires_at <= stored_now:
            raise ArchiveDownloadError(
                "ARCHIVE_DOWNLOAD_EXPIRED", "下载凭据已过期", status_code=410
            )

        state = SharedAuthState(session, secret_key=SECRET_KEY)
        context = state.load_user_and_session(
            user_id=token.owner_id,
            session_id=token.session_id,
            now=_session_epoch(aware_now),
        )
        if context is None or not context.user.password or context.user.role not in {
            "admin",
            "teacher",
        }:
            raise ArchiveDownloadError(
                "ARCHIVE_DOWNLOAD_FORBIDDEN",
                "登录会话已失效，请重新登录后再次申请下载",
                status_code=403,
            )
        owner = context.user
        current = CurrentUser(
            role=owner.role,
            account=owner.account,
            user_id=owner.id,
            email_verified=bool(owner.email_verified),
            session_id=token.session_id,
        )
        expected_snapshot = _auth_snapshot(owner, token.session_id)
        if token.auth_snapshot and not hmac.compare_digest(
            token.auth_snapshot, expected_snapshot
        ):
            raise ArchiveDownloadError(
                "ARCHIVE_DOWNLOAD_FORBIDDEN",
                "账号凭据或角色已变化，请重新登录后再次申请下载",
                status_code=403,
            )
        archive = repository.get_archive(token.archive_id)
        if archive is None:
            raise ArchiveDownloadError(
                "ARCHIVE_NOT_FOUND", "归档记录不存在", status_code=404
            )
        _authorize_archive_access(repository, archive, current, now=aware_now)
        if (
            current.role == "teacher"
            and archive.teacher_expires_at is not None
            and stored_now >= archive.teacher_expires_at
        ):
            raise ArchiveDownloadError(
                "ARCHIVE_TEACHER_EXPIRED",
                "教师下载归档包的权限已到期，请联系管理员",
                status_code=410,
            )

        download = ArchiveDownload(
            archive_id=archive.id,
            token_hash=token_hash,
            storage_id=str(archive.storage_id),
            filename=str(archive.filename or "assignment-archive.zip"),
            expected_size=(
                int(archive.archive_size)
                if isinstance(archive.archive_size, int)
                and not isinstance(archive.archive_size, bool)
                and archive.archive_size >= 0
                else None
            ),
            expires_at=token.expires_at,
        )
        session.rollback()
        if consume:
            consumed = session.execute(
                update(ArchiveDownloadToken)
                .where(
                    ArchiveDownloadToken.token_hash == token_hash,
                    ArchiveDownloadToken.used_at.is_(None),
                    ArchiveDownloadToken.expires_at > stored_now,
                    select(AssignmentArchive.id)
                    .where(
                        AssignmentArchive.id == token.archive_id,
                        AssignmentArchive.status == "ready",
                        AssignmentArchive.archived_at.is_not(None),
                    )
                    .exists(),
                )
                .values(
                    used_at=stored_now,
                    started_at=stored_now,
                    lease_expires_at=stored_now
                    + timedelta(
                        seconds=max(
                            60,
                            _env_int(
                                "ARCHIVE_DOWNLOAD_LEASE_SECONDS", 24 * 60 * 60
                            ),
                        )
                    ),
                )
            )
            if int(consumed.rowcount or 0) != 1:
                session.rollback()
                raise ArchiveDownloadError(
                    "ARCHIVE_DOWNLOAD_USED", "下载凭据已使用", status_code=410
                )
            session.commit()
        return download
    except ArchiveDownloadError:
        if session.in_transaction():
            session.rollback()
        raise
    except SQLAlchemyError as exc:
        session.rollback()
        logger.error("兑换归档下载凭据失败：kind=%s", type(exc).__name__)
        raise ArchiveDownloadError(
            "ARCHIVE_DOWNLOAD_UNAVAILABLE",
            "暂时无法开始下载，请稍后重试",
            status_code=503,
        ) from exc


def start_archive_download_lease(
    repository: Repository,
    token_hash: str,
    *,
    now: Optional[datetime] = None,
    lease_seconds: Optional[int] = None,
) -> bool:
    """Mark a consumed credential as an active stream for safe deletion."""

    stored_now = to_naive_cn(now or now_cn())
    ttl = int(
        lease_seconds
        if lease_seconds is not None
        else _env_int("ARCHIVE_DOWNLOAD_LEASE_SECONDS", 24 * 60 * 60)
    )
    lease_until = stored_now + timedelta(seconds=max(60, ttl))
    session = repository.session
    try:
        result = session.execute(
            update(ArchiveDownloadToken)
            .where(
                ArchiveDownloadToken.token_hash == token_hash,
                ArchiveDownloadToken.used_at.is_not(None),
                ArchiveDownloadToken.completed_at.is_(None),
            )
            .values(started_at=stored_now, lease_expires_at=lease_until)
        )
        session.commit()
        return int(result.rowcount or 0) == 1
    except SQLAlchemyError:
        session.rollback()
        raise


def finish_archive_download_lease(
    repository: Repository,
    token_hash: str,
    *,
    now: Optional[datetime] = None,
) -> None:
    """Release the deletion wait as soon as the response generator closes."""

    stored_now = to_naive_cn(now or now_cn())
    session = repository.session
    try:
        session.execute(
            update(ArchiveDownloadToken)
            .where(ArchiveDownloadToken.token_hash == token_hash)
            .values(completed_at=stored_now, lease_expires_at=None)
        )
        session.commit()
    except SQLAlchemyError:
        session.rollback()
        logger.warning("结束归档下载租约失败：kind=%s", "database")


def cleanup_expired_archive_download_tokens(
    repository: Repository,
    *,
    now: Optional[datetime] = None,
    batch_size: int = 500,
) -> int:
    """Delete expired or consumed archive credentials in bounded batches."""

    session = repository.session
    bind = session.get_bind()
    if not inspect(bind).has_table(ArchiveDownloadToken.__tablename__):
        return 0
    stored_now = to_naive_cn(now or now_cn())
    limit = max(1, int(batch_size))
    removed = 0
    while True:
        hashes = list(
            session.scalars(
                select(ArchiveDownloadToken.token_hash)
                .where(ArchiveDownloadToken.expires_at <= stored_now)
                .order_by(ArchiveDownloadToken.expires_at)
                .limit(limit)
            ).all()
        )
        if not hashes:
            break
        result = session.execute(
            delete(ArchiveDownloadToken).where(
                ArchiveDownloadToken.token_hash.in_(hashes),
                ArchiveDownloadToken.expires_at <= stored_now,
            )
        )
        session.commit()
        removed += int(result.rowcount or 0)
        if len(hashes) < limit:
            break
    return removed


def _auth_snapshot(user: Any, session_id: str) -> str:
    """对固定顺序的账号、角色、凭据指纹和绑定上下文做 HMAC。

    JSON 的固定键顺序与紧凑分隔符避免字段拼接歧义；密钥只存在于服务端进程。
    """

    payload = json.dumps(
        {
            "v": _AUTH_SNAPSHOT_VERSION,
            "userId": str(user.id),
            "account": str(user.account or ""),
            "role": str(user.role or ""),
            "credential": credential_fingerprint(user, secret_key=SECRET_KEY),
            "sessionId": session_id,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hmac.new(SECRET_KEY.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def _token_hash(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _prepare_session(repository: Repository) -> None:
    session = repository.session
    if session.get_bind().dialect.name == "sqlite":
        session.connection().exec_driver_sql("PRAGMA busy_timeout=5000")


def _session_epoch(now: datetime) -> float:
    """把统一业务时间换算为会话表 POSIX 秒；naive 值按北京时间解释。"""

    aware = now if now.tzinfo is not None else now.replace(tzinfo=CHINA_TZ)
    return to_epoch_seconds(aware)


def _safe_expected_size(meta: Mapping[str, Any]) -> Optional[int]:
    value = meta.get("size")
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _as_business_error(exc: HTTPException) -> SubmissionDownloadError:
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    return SubmissionDownloadError(
        str(detail.get("error_code") or "SUBMISSION_DOWNLOAD_FORBIDDEN"),
        str(detail.get("message") or "当前账号无权下载该附件"),
        status_code=exc.status_code,
    )


def create_download_token(
    repository: Repository,
    current: CurrentUser,
    submission_id: str,
    storage_id: str,
    *,
    now: Optional[datetime] = None,
    ttl_seconds: Optional[int] = None,
) -> tuple[str, datetime]:
    """签发绑定单个附件的一次性短时凭据，返回 ``(raw_token, expires_at)``。"""

    if not current.session_id:
        raise SubmissionDownloadError(
            "SUBMISSION_DOWNLOAD_RELOGIN_REQUIRED",
            "当前登录凭据不支持一次性下载，请重新登录后再试",
            status_code=401,
        )
    try:
        submission = require_accessible_submission(
            repository, current, submission_id
        )
        ensure_legacy_attachment_available(repository, submission)
    except SubmissionDownloadError:
        raise
    except HTTPException as exc:
        raise _as_business_error(exc) from exc
    meta = find_submission_attachment(submission, storage_id)
    if meta is None:
        raise SubmissionDownloadError(
            "SUBMISSION_DOWNLOAD_FILE_NOT_FOUND",
            "提交附件不存在或已更新，请刷新页面后重试",
            status_code=404,
        )

    owner = repository.get_user(current.user_id)
    if owner is None:
        raise SubmissionDownloadError(
            "SUBMISSION_DOWNLOAD_FORBIDDEN",
            "当前账号已失效，请重新登录",
            status_code=403,
        )
    aware_now = now or now_cn()
    stored_now = to_naive_cn(aware_now)
    ttl = int(
        ttl_seconds
        if ttl_seconds is not None
        else _env_int("SUBMISSION_DOWNLOAD_TOKEN_SECONDS", 120)
    )
    expires_at = stored_now + timedelta(seconds=max(1, ttl))
    raw_token = secrets.token_urlsafe(32)
    token_hash = _token_hash(raw_token)

    try:
        _prepare_session(repository)
        with repository.transaction():
            # Opportunistically bound table growth without making issuance depend
            # on the separate maintenance sweep.
            repository.session.execute(
                delete(SubmissionDownloadToken).where(
                    SubmissionDownloadToken.owner_id == current.user_id,
                    SubmissionDownloadToken.expires_at <= stored_now,
                )
            )
            repository.session.add(
                SubmissionDownloadToken(
                    token_hash=token_hash,
                    owner_id=current.user_id,
                    session_id=str(current.session_id),
                    auth_snapshot=_auth_snapshot(owner, str(current.session_id)),
                    submission_id=submission.id,
                    storage_id=storage_id,
                    created_at=stored_now,
                    expires_at=expires_at,
                    used_at=None,
                )
            )
    except SQLAlchemyError as exc:
        logger.error(
            "签发附件下载凭据失败：kind=%s", type(exc).__name__
        )
        raise SubmissionDownloadError(
            "SUBMISSION_DOWNLOAD_UNAVAILABLE",
            "暂时无法准备下载，请稍后重试",
            status_code=503,
        ) from exc
    return raw_token, expires_at


def resolve_download_token(
    repository: Repository,
    raw_token: str,
    *,
    now: Optional[datetime] = None,
    consume: bool = True,
) -> SubmissionDownload:
    """复核凭据、会话和当前资源权限，并在 ``consume=True`` 时原子核销。"""

    if not _TOKEN_RE.fullmatch(raw_token or ""):
        raise SubmissionDownloadError(
            "SUBMISSION_DOWNLOAD_INVALID", "下载凭据无效", status_code=404
        )

    aware_now = now or now_cn()
    stored_now = to_naive_cn(aware_now)
    token_hash = _token_hash(raw_token)
    session = repository.session
    try:
        _prepare_session(repository)
        token = session.get(SubmissionDownloadToken, token_hash)
        if token is None:
            raise SubmissionDownloadError(
                "SUBMISSION_DOWNLOAD_INVALID", "下载凭据无效", status_code=404
            )
        if token.used_at is not None:
            raise SubmissionDownloadError(
                "SUBMISSION_DOWNLOAD_USED", "下载凭据已使用", status_code=410
            )
        if token.expires_at <= stored_now:
            raise SubmissionDownloadError(
                "SUBMISSION_DOWNLOAD_EXPIRED", "下载凭据已过期", status_code=410
            )

        # Recheck the server-side session using the signer's account.  Snapshot
        # comparison below additionally covers password/email/role/account changes.
        state = SharedAuthState(session, secret_key=SECRET_KEY)
        context = state.load_user_and_session(
            user_id=token.owner_id,
            session_id=token.session_id,
            now=_session_epoch(aware_now),
        )
        if (
            context is None
            or not context.user.password
            or context.user.role not in {"admin", "teacher", "student"}
        ):
            raise SubmissionDownloadError(
                "SUBMISSION_DOWNLOAD_FORBIDDEN",
                "登录会话已失效，请重新登录后再次申请下载",
                status_code=403,
            )
        owner = context.user
        expected_snapshot = _auth_snapshot(owner, token.session_id)
        if not hmac.compare_digest(token.auth_snapshot, expected_snapshot):
            raise SubmissionDownloadError(
                "SUBMISSION_DOWNLOAD_FORBIDDEN",
                "账号凭据或角色已变化，请重新登录后再次申请下载",
                status_code=403,
            )

        current = CurrentUser(
            role=owner.role,
            account=owner.account,
            user_id=owner.id,
            email_verified=bool(owner.email_verified),
            session_id=token.session_id,
        )
        if current.role == "student" and not current.email_verified:
            raise SubmissionDownloadError(
                "SUBMISSION_DOWNLOAD_FORBIDDEN",
                "请先完成邮箱验证后再下载附件",
                status_code=403,
            )
        try:
            submission = require_accessible_submission(
                repository, current, token.submission_id
            )
            ensure_legacy_attachment_available(repository, submission)
        except ArchiveDownloadError:
            raise
        except SubmissionDownloadError:
            raise
        except HTTPException as exc:
            raise _as_business_error(exc) from exc

        meta = find_submission_attachment(submission, token.storage_id)
        if meta is None:
            raise SubmissionDownloadError(
                "SUBMISSION_DOWNLOAD_FILE_NOT_FOUND",
                "提交附件不存在或已更新，请刷新页面后重试",
                status_code=404,
            )

        download = SubmissionDownload(
            submission_id=submission.id,
            storage_id=token.storage_id,
            filename=str(meta.get("name") or "download"),
            expected_size=_safe_expected_size(meta),
            expires_at=token.expires_at,
        )
        # End the permission-read transaction before attempting the conditional
        # update.  Besides shortening the transaction, this avoids SQLite's
        # read-to-write snapshot upgrade race between two concurrent redeemers.
        session.rollback()
        if consume:
            consumed = session.execute(
                update(SubmissionDownloadToken)
                .where(
                    SubmissionDownloadToken.token_hash == token_hash,
                    SubmissionDownloadToken.used_at.is_(None),
                    SubmissionDownloadToken.expires_at > stored_now,
                )
                .values(used_at=stored_now)
            )
            if int(consumed.rowcount or 0) != 1:
                session.rollback()
                raise SubmissionDownloadError(
                    "SUBMISSION_DOWNLOAD_USED", "下载凭据已使用", status_code=410
                )
            session.commit()
        return download
    except SubmissionDownloadError:
        if session.in_transaction():
            session.rollback()
        raise
    except SQLAlchemyError as exc:
        session.rollback()
        logger.error("兑换附件下载凭据失败：kind=%s", type(exc).__name__)
        raise SubmissionDownloadError(
            "SUBMISSION_DOWNLOAD_UNAVAILABLE",
            "暂时无法开始下载，请稍后重试",
            status_code=503,
        ) from exc


def cleanup_expired_download_tokens(
    repository: Repository,
    *,
    now: Optional[datetime] = None,
    batch_size: int = 500,
) -> int:
    """按过期时间分批删除已过期或已用后过期的短时凭据。"""

    session = repository.session
    bind = session.get_bind()
    if not inspect(bind).has_table(SubmissionDownloadToken.__tablename__):
        return 0
    aware_now = now or now_cn()
    stored_now = to_naive_cn(aware_now)
    limit = max(1, int(batch_size))
    deleted_total = 0
    while True:
        hashes = list(
            session.scalars(
                select(SubmissionDownloadToken.token_hash)
                .where(SubmissionDownloadToken.expires_at <= stored_now)
                .order_by(SubmissionDownloadToken.expires_at)
                .limit(limit)
            ).all()
        )
        if not hashes:
            break
        result = session.execute(
            delete(SubmissionDownloadToken).where(
                SubmissionDownloadToken.token_hash.in_(hashes),
                SubmissionDownloadToken.expires_at <= stored_now,
            )
        )
        session.commit()
        deleted_total += int(result.rowcount or 0)
        if len(hashes) < limit:
            break
    return deleted_total
