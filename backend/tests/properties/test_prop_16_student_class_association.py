"""Property 16：成功创建的学生始终关联到目标班级。"""

from __future__ import annotations

import pytest
from hypothesis import given, settings, strategies as st

from app.api.deps import CurrentUser
from app.api.routes.classes import StudentPayload, create_student
from tests.support import fresh_repository, seed_scene

_non_blank = st.text(
    alphabet=st.characters(min_codepoint=33, max_codepoint=126),
    min_size=1,
    max_size=20,
)
_email_part = st.text(
    alphabet=st.characters(min_codepoint=33, max_codepoint=126, blacklist_characters="@."),
    min_size=1,
    max_size=15,
)
_valid_email = st.builds(lambda local, domain: f"{local}@{domain}.com", _email_part, _email_part)


@pytest.mark.property
@settings(max_examples=50)
@given(student_id=_non_blank, name=_non_blank, email=_valid_email)
def test_student_creation_associates_to_current_class(
    student_id: str, name: str, email: str
) -> None:
    with fresh_repository() as repo:
        scene = seed_scene(
            repo,
            now=__import__("datetime").datetime(2024, 1, 1, 12),
            teacher_account="teacher-fixture-account",
            student_id="existing-student",
        )
        teacher = CurrentUser(
            role="teacher",
            account=scene.teacher.account,
            user_id=scene.teacher.id,
            email_verified=True,
        )
        payload = create_student(
            scene.clazz.id,
            StudentPayload(studentId=student_id, name=name, email=email, password="initial-pass"),
            teacher,
            repo,
        )
        user = repo.get_user(payload["id"])
        assert user is not None
        assert user.class_id == scene.clazz.id
        assert user.student_id == student_id
        assert user.email == email
