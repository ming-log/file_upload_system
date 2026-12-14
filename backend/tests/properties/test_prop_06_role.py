"""Property 6：角色取值校验（当前小写角色契约）。

合法角色集合为 ``admin`` / ``teacher`` / ``student``。任意其它字符串都必须返回
``INVALID_ROLE``；合法集合中的每个值都必须通过。
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.core.errors import ErrorCode
from app.core.validators import VALID_ROLES, validate_role

_VALID_ROLES = ["admin", "teacher", "student"]


@pytest.mark.property
@settings(max_examples=100)
@given(role=st.one_of(st.text(), st.sampled_from(_VALID_ROLES)))
def test_validate_role_ok_iff_in_valid_roles(role: str) -> None:
    result = validate_role(role)
    expected_ok = role in VALID_ROLES
    assert result.ok is expected_ok
    if expected_ok:
        assert result.error_code is None
    else:
        assert result.error_code is ErrorCode.INVALID_ROLE


@pytest.mark.property
@settings(max_examples=100)
@given(role=st.sampled_from(_VALID_ROLES))
def test_valid_roles_always_pass(role: str) -> None:
    assert validate_role(role).ok is True
    assert set(VALID_ROLES) == {"admin", "teacher", "student"}
