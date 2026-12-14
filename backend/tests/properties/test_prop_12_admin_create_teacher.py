"""Property 12：管理员创建教师后返回当前用户模型，并保存 Argon2id 哈希。"""

from __future__ import annotations

import pytest
from hypothesis import given, settings, strategies as st

from app.api.deps import CurrentUser
from app.api.routes.users import UserPayload, create_user
from app.services.password_service import is_argon2id_hash
from tests.support import fresh_repository

_accounts = st.text(
    alphabet=st.characters(min_codepoint=33, max_codepoint=126),
    min_size=1,
    max_size=20,
)
_email_parts = st.text(
    alphabet=st.characters(min_codepoint=ord("a"), max_codepoint=ord("z")),
    min_size=1,
    max_size=8,
)


@st.composite
def _valid_emails(draw: st.DrawFn) -> str:
    return f"{draw(_email_parts)}@{draw(_email_parts)}.com"


@pytest.mark.property
@settings(max_examples=100)
@given(account=_accounts, email=_valid_emails())
def test_admin_create_teacher_returns_teacher_account(account: str, email: str) -> None:
    with fresh_repository() as repo:
        admin = CurrentUser(
            role="admin", account="admin", user_id="admin-id", email_verified=True
        )
        body = UserPayload(
            role="teacher",
            account=account,
            name="教师",
            email=email,
            password="valid-pass",
        )
        payload = create_user(body, admin, repo)

        assert payload["role"] == "teacher"
        assert payload["account"] == account
        assert "password" not in payload
        stored = repo.get_user(payload["id"])
        assert stored is not None
        assert stored.role == "teacher"
        assert stored.account == account
        assert is_argon2id_hash(stored.password)
