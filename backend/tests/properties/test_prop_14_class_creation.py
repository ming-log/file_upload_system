"""Property 14：合法班级输入经当前路由成功创建并归属教师。"""

from __future__ import annotations

import pytest
from hypothesis import given, settings, strategies as st

from app.api.deps import CurrentUser
from app.api.routes.classes import ClassPayload, create_class
from tests.support import fresh_repository

_fields = st.text(
    alphabet=st.characters(min_codepoint=33, max_codepoint=126),
    min_size=1,
    max_size=50,
)
_accounts = st.text(min_size=1, max_size=32).map(str.strip).filter(bool)


@pytest.mark.property
@settings(max_examples=100)
@given(school=_fields, grade=_fields, major=_fields, teacher_account=_accounts)
def test_class_creation_succeeds_for_valid_input(
    school: str, grade: str, major: str, teacher_account: str
) -> None:
    with fresh_repository() as repo:
        with repo.transaction():
            teacher = repo.create_user(role="teacher", account=teacher_account)
        current = CurrentUser(
            role="teacher",
            account=teacher.account,
            user_id=teacher.id,
            email_verified=True,
        )
        payload = create_class(ClassPayload(school=school, grade=grade, major=major), current, repo)
        assert payload["id"]
        stored = repo.get_class(payload["id"])
        assert stored is not None
        assert (stored.school, stored.grade, stored.major) == (school, grade, major)
        assert stored.teacher_id == teacher.id
