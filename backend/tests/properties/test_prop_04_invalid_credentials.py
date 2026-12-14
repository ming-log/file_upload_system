"""Property 4：教职工凭据不匹配时拒绝登录且不签发令牌。"""

from __future__ import annotations

from datetime import datetime

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from app.core.errors import ErrorCode
from app.services.auth_service import AuthService
from tests.support import fresh_repository

_NOW = datetime(2024, 1, 1, 12, 0, 0)
_non_blank = st.text(min_size=1, max_size=40).filter(lambda s: s.strip() != "")
_roles = st.sampled_from(["admin", "teacher"])


@pytest.mark.property
@settings(max_examples=100)
@given(account=_non_blank, provided_password=_non_blank)
def test_login_rejected_when_account_does_not_exist(
    account: str, provided_password: str
) -> None:
    with fresh_repository() as repo:
        result = AuthService(repo).login(account, provided_password, _NOW)
        assert result.ok is False
        assert result.token is None
        assert result.error_code is ErrorCode.INVALID_CREDENTIALS


@pytest.mark.property
@settings(max_examples=100)
@given(
    account=_non_blank,
    role=_roles,
    stored_password=_non_blank,
    provided_password=_non_blank,
)
def test_login_rejected_when_password_mismatch(
    account: str, role: str, stored_password: str, provided_password: str
) -> None:
    assume(provided_password != stored_password)
    with fresh_repository() as repo:
        with repo.transaction():
            repo.create_user(
                role=role,
                account=account,
                password=stored_password,
            )
        result = AuthService(repo).login(account, provided_password, _NOW)
        assert result.ok is False
        assert result.token is None
        assert result.error_code is ErrorCode.INVALID_CREDENTIALS
