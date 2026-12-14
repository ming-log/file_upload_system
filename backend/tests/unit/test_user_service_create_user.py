"""现用教职工创建路由的示例/边界测试。

文件名为兼容旧测试路径保留；被测对象已迁移为 ``app.api.routes.users`` 与
``Repository``，不再恢复已废弃的 ``UserService``。
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import select

from app.api.deps import CurrentUser
from app.api.routes.users import UserPayload, _payload_error, create_user
from app.core.errors import ErrorCode
from app.db import create_all, create_db_engine, create_session_factory
from app.models import User
from app.repository import Repository
from app.services.password_service import is_argon2id_hash, password_validation_error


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
def admin() -> CurrentUser:
    return CurrentUser(role="admin", account="admin", user_id="admin-id")


@pytest.mark.unit
@pytest.mark.parametrize("role", ["admin", "teacher"])
def test_create_user_success_persists_all_fields(
    repo: Repository, admin: CurrentUser, role: str
) -> None:
    body = UserPayload(
        role=role,
        account=f"acc_{role}",
        name="用户",
        email=f"{role}@example.com",
        password="secret1",
    )
    payload = create_user(body, admin, repo)
    assert payload["role"] == role
    assert payload["account"] == f"acc_{role}"
    assert "password" not in payload
    stored = repo.get_user(payload["id"])
    assert stored is not None
    assert stored.email == f"{role}@example.com"
    assert stored.password != "secret1"
    assert is_argon2id_hash(stored.password)


@pytest.mark.unit
@pytest.mark.parametrize("role,account", [("", "acc"), ("   ", "acc")])
def test_create_user_missing_role(repo: Repository, role: str, account: str) -> None:
    body = UserPayload(role=role, account=account, name="用户", email="u@e.com", password="secret1")
    assert _payload_error(repo, body, require_password=True) == ErrorCode.MISSING_REQUIRED_FIELD.value


@pytest.mark.unit
@pytest.mark.parametrize("account", ["", "   "])
def test_create_user_missing_account(repo: Repository, account: str) -> None:
    body = UserPayload(role="teacher", account=account, name="用户", email="u@e.com", password="secret1")
    assert _payload_error(repo, body, require_password=True) == ErrorCode.MISSING_REQUIRED_FIELD.value


@pytest.mark.unit
def test_create_user_missing_field_creates_no_record(repo: Repository) -> None:
    body = UserPayload(role="", account="", name="用户", email="u@e.com", password="secret1")
    assert _payload_error(repo, body, require_password=True) is not None
    assert repo.session.scalar(select(User).limit(1)) is None


@pytest.mark.unit
@pytest.mark.parametrize("role", ["student", "root", "guest"])
def test_create_user_invalid_role(repo: Repository, role: str) -> None:
    body = UserPayload(role=role, account="acc", name="用户", email="u@e.com", password="secret1")
    assert _payload_error(repo, body, require_password=True) == ErrorCode.INVALID_ROLE.value


@pytest.mark.unit
@pytest.mark.parametrize("email", ["", "bad-email", "@e.com", "u@", "u@e", "a@@b.com"])
def test_create_user_invalid_email(repo: Repository, email: str) -> None:
    body = UserPayload(role="teacher", account="acc", name="用户", email=email, password="secret1")
    error = _payload_error(repo, body, require_password=True)
    assert error in {
        ErrorCode.MISSING_REQUIRED_FIELD.value,
        ErrorCode.INVALID_EMAIL_FORMAT.value,
    }


@pytest.mark.unit
def test_create_user_duplicate_account_rejected(repo: Repository) -> None:
    with repo.transaction():
        first = repo.create_user(role="teacher", account="dup", email="first@e.com", password="p1")
    body = UserPayload(role="teacher", account="dup", name="重复", email="second@e.com", password="secret2")
    assert _payload_error(repo, body, require_password=True) == ErrorCode.DUPLICATE_ACCOUNT.value
    users = list(repo.session.scalars(select(User).where(User.account == "dup")).all())
    assert len(users) == 1
    assert users[0].id == first.id
    assert users[0].email == "first@e.com"


@pytest.mark.unit
@pytest.mark.parametrize("password", [None, "", " ", "12345"])
def test_create_user_empty_or_short_password_rejected(password) -> None:
    assert password_validation_error(password) is not None
