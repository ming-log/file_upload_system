"""Property 8：当前路由的必填字段缺失统一拒绝且零写入。

旧版 ``*_service`` 已删除；这里直接覆盖现行路由校验器和 ``AuthService``。
学生邮箱当前为可选，因此学生必填项是学号、姓名和初始密码。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import func, select

from app.api.deps import CurrentUser
from app.api.routes.assignments import AssignmentPayload, _validate_payload as validate_assignment
from app.api.routes.classes import ClassPayload, StudentPayload, _student_error, _validate_class_payload
from app.api.routes.courses import CoursePayload, _validate_payload as validate_course
from app.api.routes.users import UserPayload, _payload_error
from app.core.errors import ErrorCode
from app.models import Assignment, Class, Course, User
from app.services.auth_service import AuthService
from tests.support import fresh_repository

_NOW = datetime(2024, 1, 1, 12, 0)
_BLANKS = st.sampled_from(["", " ", "  ", "\t", "\n", " \t ", "\r\n"])
_TEXT = st.text(
    alphabet=st.characters(min_codepoint=33, max_codepoint=126),
    min_size=1,
    max_size=20,
)
_EMAIL = st.builds(
    lambda local, domain: f"{local}@{domain}.com",
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=8),
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=8),
)


def _at_least_one_blank(valid: tuple[st.SearchStrategy, ...]) -> st.SearchStrategy[tuple]:
    @st.composite
    def strategy(draw: st.DrawFn) -> tuple:
        flags = draw(st.lists(st.booleans(), min_size=len(valid), max_size=len(valid)))
        if not any(flags):
            flags[draw(st.integers(0, len(valid) - 1))] = True
        return tuple(
            draw(_BLANKS) if blank else draw(item)
            for blank, item in zip(flags, valid)
        )
    return strategy()


def _http_code(exc: HTTPException) -> str:
    return str(exc.detail["error_code"])


def _count(repo, model: type) -> int:
    return int(repo.session.scalar(select(func.count()).select_from(model)) or 0)


@pytest.mark.property
@settings(max_examples=50)
@given(fields=_at_least_one_blank((_TEXT, _TEXT)))
def test_login_missing_required_field_rejected(fields: tuple[str, str]) -> None:
    with fresh_repository() as repo:
        account, password = fields
        result = AuthService(repo).login(account, password, _NOW)
        assert result.error_code is ErrorCode.MISSING_REQUIRED_FIELD
        assert result.token is None


@pytest.mark.property
@settings(max_examples=50)
@given(fields=_at_least_one_blank((_TEXT, _TEXT)), email=_EMAIL)
def test_create_staff_missing_required_field_rejected(
    fields: tuple[str, str], email: str
) -> None:
    with fresh_repository() as repo:
        role, account = fields
        body = UserPayload(role=role, account=account, name="用户", email=email, password="valid-pass")
        error = _payload_error(repo, body, require_password=True)
        assert error == ErrorCode.MISSING_REQUIRED_FIELD.value
        assert _count(repo, User) == 0


@pytest.mark.property
@settings(max_examples=50)
@given(fields=_at_least_one_blank((_TEXT, _TEXT)), email=_EMAIL)
def test_create_student_missing_required_field_rejected(
    fields: tuple[str, str], email: str
) -> None:
    with fresh_repository() as repo:
        student_id, name = fields
        body = StudentPayload(studentId=student_id, name=name, email=email, password="valid-pass")
        error = _student_error(repo, body, "清华大学", require_password=True)
        assert error == ErrorCode.MISSING_REQUIRED_FIELD.value
        assert _count(repo, User) == 0


@pytest.mark.property
@settings(max_examples=50)
@given(fields=_at_least_one_blank((_TEXT, _TEXT, _TEXT)))
def test_create_class_missing_required_field_rejected(fields: tuple[str, str, str]) -> None:
    from fastapi import HTTPException

    school, grade, major = fields
    with pytest.raises(HTTPException) as caught:
        _validate_class_payload(ClassPayload(school=school, grade=grade, major=major))
    assert _http_code(caught.value) == ErrorCode.MISSING_REQUIRED_FIELD.value


@pytest.mark.property
@settings(max_examples=50)
@given(fields=_at_least_one_blank((_TEXT, _TEXT, _TEXT)))
def test_create_course_missing_required_field_rejected(fields: tuple[str, str, str]) -> None:
    semester, name, class_id = fields
    with pytest.raises(HTTPException) as caught:
        validate_course(CoursePayload(semester=semester, name=name, classId=class_id))
    assert _http_code(caught.value) == ErrorCode.MISSING_REQUIRED_FIELD.value


@pytest.mark.property
@settings(max_examples=50)
@given(fields=_at_least_one_blank((_TEXT, _TEXT)))
def test_create_assignment_missing_required_field_rejected(fields: tuple[str, str]) -> None:
    with fresh_repository() as repo:
        title, course_id = fields
        admin = CurrentUser(role="admin", account="admin", user_id="admin-id")
        body = AssignmentPayload(
            title=title,
            content="",
            courseId=course_id,
            allowedFileTypes=[".pdf"],
            maxFileSizeMB=5,
            deadline=_NOW + timedelta(days=1),
        )
        with pytest.raises(HTTPException) as caught:
            validate_assignment(body, repo, admin)
        assert _http_code(caught.value) == ErrorCode.MISSING_REQUIRED_FIELD.value
        assert _count(repo, Assignment) == 0
