"""Property 5：存储密码为空的用户不得通过密码登录。"""

from __future__ import annotations

from datetime import datetime

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.core.errors import ErrorCode
from app.services.auth_service import AuthService
from tests.support import fresh_repository, seed_scene

_NOW = datetime(2024, 1, 1, 12, 0, 0)
_role = st.sampled_from(["admin", "teacher", "student"])
_account = st.text(min_size=1).filter(lambda s: s.strip() != "")
_empty_password = st.sampled_from([None, ""])
_attempt_password = st.text(min_size=1).filter(lambda s: s.strip() != "")


@pytest.mark.property
@settings(max_examples=100)
@given(
    role=_role,
    account=_account,
    stored_password=_empty_password,
    attempt_password=_attempt_password,
)
def test_empty_stored_password_rejects_password_login(
    role: str, account: str, stored_password: str | None, attempt_password: str
) -> None:
    with fresh_repository() as repo:
        if role == "student":
            scene = seed_scene(repo, now=_NOW, student_id=account)
            with repo.transaction():
                scene.student.password = stored_password
            result = AuthService(repo).login_student(
                scene.clazz.school, account, attempt_password, _NOW
            )
        else:
            with repo.transaction():
                repo.create_user(
                    role=role,
                    account=account,
                    email="user@example.com",
                    password=stored_password,
                )
            result = AuthService(repo).login(account, attempt_password, _NOW)

        assert result.ok is False
        assert result.token is None
        assert result.error_code is ErrorCode.PASSWORD_RESET_REQUIRED
