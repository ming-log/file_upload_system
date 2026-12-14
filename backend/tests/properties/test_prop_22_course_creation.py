"""Property 22：合法课程经当前路由创建并正确关联班级与教师。"""

from __future__ import annotations

import pytest
from hypothesis import given, settings, strategies as st

from app.api.deps import CurrentUser
from app.api.routes.courses import CoursePayload, create_course
from tests.support import fresh_repository

_non_blank_1_50 = st.text(
    alphabet=st.characters(min_codepoint=33, max_codepoint=126),
    min_size=1,
    max_size=50,
)
_teacher_accounts = st.text(min_size=1, max_size=32).map(str.strip).filter(bool)


@pytest.mark.property
@settings(max_examples=100)
@given(semester=_non_blank_1_50, name=_non_blank_1_50, teacher_account=_teacher_accounts)
def test_course_creation_succeeds_and_associates_class(
    semester: str, name: str, teacher_account: str
) -> None:
    with fresh_repository() as repo:
        with repo.transaction():
            teacher = repo.create_user(role="teacher", account=teacher_account)
            clazz = repo.create_class(
                school="S", grade="G", major="M", teacher_id=teacher.id
            )
        current = CurrentUser(
            role="teacher",
            account=teacher.account,
            user_id=teacher.id,
            email_verified=True,
        )
        payload = create_course(
            CoursePayload(semester=semester, name=name, classId=clazz.id), current, repo
        )
        stored = repo.get_course(payload["id"])
        assert stored is not None
        assert stored.class_id == clazz.id
        assert stored.teacher_id == teacher.id
        assert stored.name == name
