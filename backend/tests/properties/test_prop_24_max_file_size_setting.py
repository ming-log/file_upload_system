"""Property 24：作业最大文件大小边界为 1..500 MB（现行路由契约）。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from hypothesis import given, settings, strategies as st

from app.api.deps import CurrentUser
from app.api.routes.assignments import AssignmentPayload, _validate_payload
from app.core.errors import ErrorCode
from tests.support import fresh_repository

MIN_MB = 1
MAX_MB = 500
_NOW = datetime(2024, 1, 1, 12)


@pytest.mark.property
@settings(max_examples=100)
@given(value=st.integers(min_value=-100, max_value=1000))
def test_validate_max_file_size_iff_in_range(value: int) -> None:
    with fresh_repository() as repo:
        with repo.transaction():
            teacher = repo.create_user(role="teacher", account="teacher")
            clazz = repo.create_class(school="S", grade="G", major="M", teacher_id=teacher.id)
            course = repo.create_course(
                semester="2026秋", name="课程", class_id=clazz.id, teacher_id=teacher.id
            )
        admin = CurrentUser(role="admin", account="admin", user_id="admin-id")
        body = AssignmentPayload(
            title="作业",
            content="",
            courseId=course.id,
            allowedFileTypes=[".pdf"],
            maxFileSizeMB=value,
            deadline=_NOW + timedelta(days=1),
        )
        if MIN_MB <= value <= MAX_MB:
            assert _validate_payload(body, repo, admin) == [".pdf"]
        else:
            with pytest.raises(HTTPException) as caught:
                _validate_payload(body, repo, admin)
            assert caught.value.detail["error_code"] == ErrorCode.INVALID_MAX_FILE_SIZE.value


def test_boundaries_are_inclusive() -> None:
    with fresh_repository() as repo:
        with repo.transaction():
            teacher = repo.create_user(role="teacher", account="teacher")
            clazz = repo.create_class(school="S", grade="G", major="M", teacher_id=teacher.id)
            course = repo.create_course(
                semester="2026秋", name="课程", class_id=clazz.id, teacher_id=teacher.id
            )
        admin = CurrentUser(role="admin", account="admin", user_id="admin-id")
        for value in (MIN_MB, MAX_MB):
            body = AssignmentPayload(
                title="作业",
                courseId=course.id,
                allowedFileTypes=[".pdf"],
                maxFileSizeMB=value,
                deadline=_NOW + timedelta(days=1),
            )
            assert _validate_payload(body, repo, admin) == [".pdf"]
