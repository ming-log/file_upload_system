"""Property 11：角色门控矩阵由当前 ``require_roles`` 统一裁决。

管理员可管理全局资源；教师可进入教学管理路由（对象归属另由 access 层校验）；
学生只能进入学生路由且必须先完成邮箱验证。任意不匹配角色均返回 ``FORBIDDEN``。
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from hypothesis import given, settings, strategies as st

from app.api.deps import CurrentUser, require_roles
from app.core.errors import ErrorCode

_ROLES = st.sampled_from(["admin", "teacher", "student", "", "root"])


def _assert_gate(allowed: tuple[str, ...], role: str) -> None:
    user = CurrentUser(
        role=role,
        account="actor",
        user_id="actor-id",
        email_verified=True,
    )
    dependency = require_roles(*allowed)
    if role in allowed:
        assert dependency(user) == user
    else:
        with pytest.raises(HTTPException) as caught:
            dependency(user)
        assert caught.value.status_code == 403
        assert caught.value.detail["error_code"] == ErrorCode.FORBIDDEN.value


@pytest.mark.property
@settings(max_examples=100)
@given(role=_ROLES)
def test_manage_staff_gate(role: str) -> None:
    _assert_gate(("admin",), role)


@pytest.mark.property
@settings(max_examples=100)
@given(role=_ROLES)
def test_manage_classes_gate(role: str) -> None:
    _assert_gate(("admin", "teacher"), role)


@pytest.mark.property
@settings(max_examples=100)
@given(role=_ROLES)
def test_manage_students_gate(role: str) -> None:
    _assert_gate(("admin", "teacher"), role)


@pytest.mark.property
@settings(max_examples=100)
@given(role=_ROLES)
def test_manage_courses_gate(role: str) -> None:
    _assert_gate(("admin", "teacher"), role)


@pytest.mark.property
@settings(max_examples=100)
@given(role=_ROLES)
def test_manage_assignments_gate(role: str) -> None:
    _assert_gate(("admin", "teacher"), role)


@pytest.mark.property
@settings(max_examples=100)
@given(role=_ROLES)
def test_submit_gate(role: str) -> None:
    _assert_gate(("student",), role)


def test_unverified_student_is_denied_even_when_role_matches() -> None:
    user = CurrentUser(
        role="student",
        account="S001",
        user_id="student-id",
        email_verified=False,
    )
    with pytest.raises(HTTPException) as caught:
        require_roles("student")(user)
    assert caught.value.status_code == 403
    assert "验证" in caught.value.detail["message"]
