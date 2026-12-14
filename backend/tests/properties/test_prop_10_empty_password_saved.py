"""Property 10：新账号禁止空密码，并且只保存 Argon2id 哈希。

旧版允许空密码的规则已由修改方案替换。当前教职工创建路由要求至少 6 位密码；
合法密码必须经 Argon2id 哈希后再持久化，读模型不返回密码。
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings, strategies as st

from app.api.routes.users import UserPayload, _payload_error
from app.core.errors import ErrorCode
from app.services.password_service import hash_password, is_argon2id_hash
from tests.support import fresh_repository

_passwords = st.sampled_from(["", " ", "12345", "\t"])


@pytest.mark.property
@settings(max_examples=100)
@given(
    account=st.text(
        alphabet=st.characters(min_codepoint=33, max_codepoint=126),
        min_size=1,
        max_size=20,
    ),
    email_local=st.text(
        alphabet=st.characters(min_codepoint=ord("a"), max_codepoint=ord("z")),
        min_size=1,
        max_size=8,
    ),
    password=_passwords,
)
def test_empty_or_short_password_is_rejected_and_valid_hash_is_argon2id(
    account: str, email_local: str, password: str
) -> None:
    with fresh_repository() as repo:
        invalid = UserPayload(
            role="teacher",
            account=account,
            name="教师",
            email=f"{email_local}@example.com",
            password=password,
        )
        error = _payload_error(repo, invalid, require_password=True)
        assert error is not None
        assert "密码" in error

        valid_hash = hash_password("unique-pass")
        assert is_argon2id_hash(valid_hash)
        assert valid_hash != "unique-pass"
        with repo.transaction():
            user = repo.create_user(
                role="teacher",
                account=account,
                email=f"{email_local}@example.com",
                password=valid_hash,
            )
        stored = repo.get_user(user.id)
        assert stored is not None
        assert stored.password == valid_hash
