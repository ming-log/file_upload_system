"""Property 9：教职工账号唯一性不可破坏。

当前接口把管理员/教师账号限定为 ``admin`` / ``teacher`` 命名空间。同一账号第二次
创建必须返回 ``DUPLICATE_ACCOUNT``，且原有记录不被覆盖。
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.api.routes.users import UserPayload, _payload_error
from app.core.errors import ErrorCode
from app.models import User
from tests.support import fresh_repository

_roles = st.sampled_from(["admin", "teacher"])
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
@given(account=_accounts, role1=_roles, email1=_valid_emails(), role2=_roles, email2=_valid_emails())
def test_account_uniqueness_is_unbreakable(
    account: str, role1: str, email1: str, role2: str, email2: str
) -> None:
    with fresh_repository() as repo:
        with repo.transaction():
            first = repo.create_user(
                role=role1,
                account=account,
                email=email1,
                password="initial-pass",
            )
        assert repo.account_exists(account)

        second = UserPayload(
            role=role2,
            account=account,
            name="重复账号",
            email=email2,
            password="second-pass",
        )
        error = _payload_error(repo, second, require_password=True)
        assert error == ErrorCode.DUPLICATE_ACCOUNT.value

        users = repo.session.query(User).filter(User.account == account).all()
        assert len(users) == 1
        stored = users[0]
        assert stored.id == first.id
        assert stored.role == role1
        assert stored.email == email1
        assert stored.password == "initial-pass"
