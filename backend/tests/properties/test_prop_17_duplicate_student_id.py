"""Property 17：学号在同一学校内唯一，跨学校允许重复。"""

from __future__ import annotations

from datetime import datetime

import pytest
from hypothesis import given, settings, strategies as st

from app.api.routes.classes import StudentPayload, _student_error
from app.core.errors import ErrorCode
from tests.support import fresh_repository

_NOW = datetime(2024, 1, 1, 12)
_non_blank = st.text(
    alphabet=st.characters(min_codepoint=33, max_codepoint=126),
    min_size=1,
    max_size=20,
)


@pytest.mark.property
@settings(max_examples=100)
@given(student_id=_non_blank, name=_non_blank)
def test_duplicate_student_id_rejected_only_in_same_school(
    student_id: str, name: str
) -> None:
    with fresh_repository() as repo:
        with repo.transaction():
            teacher = repo.create_user(role="teacher", account="teacher-fixture")
            class_a = repo.create_class(
                school="清华大学", grade="2026", major="软件工程", teacher_id=teacher.id
            )
            class_b = repo.create_class(
                school="北京大学", grade="2026", major="计算机", teacher_id=teacher.id
            )
            repo.create_user(
                role="student",
                account=student_id,
                name="已有学生",
                password="initial-pass",
                student_id=student_id,
                class_id=class_a.id,
            )
        body = StudentPayload(
            studentId=student_id,
            name=name,
            email="",
            password="second-pass",
        )
        same_school = _student_error(repo, body, "清华大学", require_password=True)
        other_school = _student_error(repo, body, "北京大学", require_password=True)
        assert same_school == ErrorCode.DUPLICATE_STUDENT_ID.value
        assert other_school is None
