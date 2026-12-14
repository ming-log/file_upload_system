"""AuthService 示例/边界测试：教职工与学生双入口、Argon2 兼容与令牌边界。"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone

import pytest
from jose import jwt

from app.core.errors import ErrorCode
from app.core.validators import compute_token_expiry
from app.db import create_all, create_db_engine, create_session_factory
from app.repository import Repository
from app.services.auth_service import ALGORITHM, SECRET_KEY, AuthService
from app.services.password_service import hash_password, is_argon2id_hash

NOW = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture()
def repo() -> Iterator[Repository]:
    engine = create_db_engine()
    create_all(engine)
    session = create_session_factory(engine)()
    try:
        yield Repository(session)
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def service(repo: Repository) -> AuthService:
    return AuthService(repo)


def _create_staff(
    repo: Repository,
    *,
    role: str = "teacher",
    account: str = "alice",
    password: str | None = "secret",
) -> None:
    with repo.transaction():
        repo.create_user(role=role, account=account, email="user@example.com", password=password)


def _create_student(repo: Repository, *, student_id: str = "S001", password: str | None = "student-pass") -> None:
    with repo.transaction():
        teacher = repo.create_user(role="teacher", account="teacher", password="pw")
        clazz = repo.create_class(school="S", grade="G", major="M", teacher_id=teacher.id)
        repo.create_user(
            role="student",
            account=student_id,
            name="学生",
            email="student@example.com",
            password=password,
            student_id=student_id,
            class_id=clazz.id,
        )


@pytest.mark.unit
@pytest.mark.parametrize("role", ["admin", "teacher"])
def test_staff_login_success_returns_token_and_role(
    service: AuthService, repo: Repository, role: str
) -> None:
    _create_staff(repo, role=role, account="alice", password="secret")
    result = service.login("alice", "secret", NOW)
    assert result.ok is True
    assert result.error_code is None
    assert result.token is not None
    assert result.role == role


@pytest.mark.unit
def test_student_login_uses_school_and_id(repo: Repository) -> None:
    _create_student(repo, student_id="S001", password="student-pass")
    result = AuthService(repo).login_student("S", "S001", "student-pass", NOW)
    assert result.ok is True
    assert result.role == "student"
    assert result.token is not None


@pytest.mark.unit
def test_login_success_token_verifies_with_same_role_and_account(
    service: AuthService, repo: Repository
) -> None:
    _create_staff(repo, role="teacher", account="bob", password="pw123")
    login = service.login("bob", "pw123", NOW)
    assert login.ok is True and login.token is not None
    verified = service.verify_token(login.token, NOW)
    assert verified.ok is True
    assert verified.error_code is None
    assert verified.role == "teacher"
    assert verified.account == "bob"


@pytest.mark.unit
def test_login_success_token_expiry_is_30_minutes_after_now(
    service: AuthService, repo: Repository
) -> None:
    _create_staff(repo, role="teacher", account="carol", password="pw")
    login = service.login("carol", "pw", NOW)
    assert login.ok is True and login.token is not None
    claims = jwt.decode(
        login.token, SECRET_KEY, algorithms=[ALGORITHM], options={"verify_exp": False}
    )
    expected_expiry = compute_token_expiry(NOW)
    assert claims["exp"] == int(expected_expiry.timestamp())
    assert claims["exp"] == int((NOW + timedelta(minutes=30)).timestamp())


@pytest.mark.unit
def test_token_valid_before_expiry_invalid_after(service: AuthService, repo: Repository) -> None:
    _create_staff(repo, role="admin", account="dave", password="pw")
    login = service.login("dave", "pw", NOW)
    assert login.ok is True and login.token is not None
    still_valid = service.verify_token(login.token, NOW + timedelta(minutes=29))
    assert still_valid.ok is True
    expired = service.verify_token(login.token, NOW + timedelta(minutes=31))
    assert expired.ok is False
    assert expired.error_code is ErrorCode.UNAUTHENTICATED


@pytest.mark.unit
@pytest.mark.parametrize(
    "account,password",
    [("", "pw"), ("acc", ""), ("", ""), ("   ", "pw"), ("acc", "   ")],
)
def test_login_missing_required_fields(
    service: AuthService, account: str, password: str
) -> None:
    result = service.login(account, password, NOW)
    assert result.ok is False
    assert result.error_code is ErrorCode.MISSING_REQUIRED_FIELD
    assert result.token is None


@pytest.mark.unit
def test_login_wrong_password_returns_invalid_credentials(service: AuthService, repo: Repository) -> None:
    _create_staff(repo, role="teacher", account="erin", password="correct")
    result = service.login("erin", "wrong", NOW)
    assert result.ok is False
    assert result.error_code is ErrorCode.INVALID_CREDENTIALS


@pytest.mark.unit
def test_login_nonexistent_account_returns_invalid_credentials(service: AuthService) -> None:
    result = service.login("ghost", "whatever", NOW)
    assert result.ok is False
    assert result.error_code is ErrorCode.INVALID_CREDENTIALS


@pytest.mark.unit
def test_argon2id_password_login_and_plaintext_compatibility(repo: Repository) -> None:
    hashed = hash_password("hash-pass")
    assert is_argon2id_hash(hashed)
    with repo.transaction():
        repo.create_user(role="teacher", account="hashed", password=hashed)
        repo.create_user(role="teacher", account="legacy", password="legacy-pass")
    service = AuthService(repo)
    assert service.login("hashed", "hash-pass", NOW).ok is True
    assert service.login("legacy", "legacy-pass", NOW).ok is True


@pytest.mark.unit
@pytest.mark.parametrize("stored_password", [None, ""])
def test_login_empty_stored_password_requires_reset(
    service: AuthService, repo: Repository, stored_password
) -> None:
    _create_staff(repo, role="teacher", account="frank", password=stored_password)
    result = service.login("frank", "anything", NOW)
    assert result.ok is False
    assert result.error_code is ErrorCode.PASSWORD_RESET_REQUIRED


@pytest.mark.unit
@pytest.mark.parametrize("token", [None, "", "   ", "not-a-jwt", "abc.def.ghi"])
def test_verify_token_missing_or_garbage_unauthenticated(service: AuthService, token) -> None:
    result = service.verify_token(token, NOW)
    assert result.ok is False
    assert result.error_code is ErrorCode.UNAUTHENTICATED
    assert result.role is None
    assert result.account is None


@pytest.mark.unit
def test_verify_token_expired_unauthenticated(service: AuthService, repo: Repository) -> None:
    _create_staff(repo, role="teacher", account="grace", password="pw")
    login = service.login("grace", "pw", NOW)
    assert login.ok is True and login.token is not None
    result = service.verify_token(login.token, NOW + timedelta(hours=1))
    assert result.ok is False
    assert result.error_code is ErrorCode.UNAUTHENTICATED
