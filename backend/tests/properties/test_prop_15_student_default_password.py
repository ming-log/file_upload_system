"""Property 15：学生密码必须显式提供，持久化为 Argon2id 哈希。

旧版“空密码自动使用统一默认密码”的做法已废弃；当前每个学生都必须由导入方提供
独立初始密码。
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings, strategies as st

from app.api.deps import CurrentUser
from app.api.routes.classes import StudentPayload, create_student
from app.services.password_service import is_argon2id_hash, verify_password
from tests.support import fresh_repository, seed_scene

_student_ids = st.text(
    alphabet=st.characters(min_codepoint=33, max_codepoint=126),
    min_size=1,
    max_size=20,
)
_names = st.text(
    alphabet=st.characters(min_codepoint=33, max_codepoint=126),
    min_size=1,
    max_size=20,
)
_passwords = st.text(
    alphabet=st.characters(min_codepoint=33, max_codepoint=126),
    min_size=6,
    max_size=20,
)


@pytest.mark.property
@settings(max_examples=50)
@given(student_id=_student_ids, name=_names, password=_passwords)
def test_student_password_is_hashed_without_default(
    student_id: str, name: str, password: str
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
            StudentPayload(studentId=student_id, name=name, email="", password=password),
            teacher,
            repo,
        )
        stored = repo.get_user(payload["id"])
        assert stored is not None
        assert stored.class_id == scene.clazz.id
        assert stored.password != password
        assert is_argon2id_hash(stored.password)
        assert verify_password(password, stored.password)
