"""Property 21：关联班级/课程不存在时路由拒绝且零写入。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from hypothesis import given, settings, strategies as st

from app.api.deps import CurrentUser
from app.api.routes.assignments import AssignmentPayload, create_assignment
from app.api.routes.courses import CoursePayload, create_course
from app.core.errors import ErrorCode
from app.models import Assignment, Course
from tests.support import fresh_repository

_NOW = datetime(2024, 1, 1, 12)
_non_blank = st.text(
    alphabet=st.characters(min_codepoint=33, max_codepoint=126),
    min_size=1,
    max_size=20,
)


def _assert_http_code(exc: HTTPException, code: ErrorCode) -> None:
    assert exc.status_code == 404
    assert exc.detail["error_code"] == code.value


@pytest.mark.property
@settings(max_examples=100)
@given(class_id=_non_blank, semester=_non_blank, name=_non_blank)
def test_create_course_rejected_when_class_missing(
    class_id: str, semester: str, name: str
) -> None:
    with fresh_repository() as repo:
        admin = CurrentUser(role="admin", account="admin", user_id="admin-id")
        with pytest.raises(HTTPException) as caught:
            create_course(CoursePayload(semester=semester, name=name, classId=class_id), admin, repo)
        _assert_http_code(caught.value, ErrorCode.CLASS_NOT_FOUND)
        assert repo.list_courses() == []


@pytest.mark.property
@settings(max_examples=100)
@given(course_id=_non_blank, title=_non_blank)
def test_create_assignment_rejected_when_course_missing(
    course_id: str, title: str
) -> None:
    with fresh_repository() as repo:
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
            create_assignment(body, admin, repo)
        _assert_http_code(caught.value, ErrorCode.COURSE_NOT_FOUND)
        assert repo.list_assignments() == []
