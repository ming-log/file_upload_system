"""Property 25：作业最大文件大小缺省值由当前 API 模型给出。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from hypothesis import given, settings, strategies as st

from app.api.deps import CurrentUser
from app.api.routes.assignments import AssignmentPayload, create_assignment
from tests.support import fresh_repository

_NOW = datetime(2024, 1, 1, 12)


@pytest.mark.property
@settings(max_examples=100)
@given(
    title=st.text(
        alphabet=st.characters(min_codepoint=33, max_codepoint=126),
        min_size=1,
        max_size=50,
    )
)
def test_default_max_file_size_is_20mb(title: str) -> None:
    with fresh_repository() as repo:
        with repo.transaction():
            teacher = repo.create_user(role="teacher", account="teacher")
            clazz = repo.create_class(school="S", grade="G", major="M", teacher_id=teacher.id)
            course = repo.create_course(
                semester="2026秋", name="课程", class_id=clazz.id, teacher_id=teacher.id
            )
        admin = CurrentUser(role="admin", account="admin", user_id="admin-id")
        body = AssignmentPayload(
            title=title,
            courseId=course.id,
            allowedFileTypes=[".pdf"],
            deadline=_NOW + timedelta(days=1),
        )
        assert body.maxFileSizeMB == 20
        payload = create_assignment(body, admin, repo, now=_NOW)
        assert payload["maxFileSizeMB"] == 20
