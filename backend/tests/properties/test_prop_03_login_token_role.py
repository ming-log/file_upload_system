"""Property 3：登录成功令牌中的角色等于当前用户角色。

教职工走 ``AuthService.login``；学生走学校+学号入口 ``login_student``。两条路径
都签发含真实角色的 JWT，必须能由 ``verify_token`` 原样验证。
"""

from __future__ import annotations

from datetime import datetime

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from jose import jwt

from app.services.auth_service import ALGORITHM, SECRET_KEY, AuthService
from tests.support import fresh_repository, seed_scene

_ROLES = ["admin", "teacher", "student"]
_accounts = st.text(min_size=1, max_size=64).filter(lambda s: s.strip() != "")
_passwords = st.text(min_size=1, max_size=255).filter(lambda s: s.strip() != "")
_now = st.datetimes(min_value=datetime(1970, 1, 2), max_value=datetime(2100, 1, 1))


@pytest.mark.property
@settings(max_examples=100)
@given(role=st.sampled_from(_ROLES), account=_accounts, password=_passwords, now=_now)
def test_login_token_role_matches_user_role(
    role: str, account: str, password: str, now: datetime
) -> None:
    with fresh_repository() as repo:
        if role == "student":
            scene = seed_scene(
                repo,
                now=datetime(2024, 1, 1, 12),
                student_id=account,
                student_password=password,
            )
            result = AuthService(repo).login_student(
                scene.clazz.school, account, password, now
            )
            user_id = scene.student.id
        else:
            with repo.transaction():
                user = repo.create_user(
                    role=role,
                    account=account,
                    email="user@example.com",
                    password=password,
                )
            result = AuthService(repo).login(account, password, now)
            user_id = user.id

        assert result.ok is True
        assert result.token is not None
        assert result.role == role
        claims = jwt.decode(
            result.token,
            SECRET_KEY,
            algorithms=[ALGORITHM],
            options={"verify_exp": False},
        )
        assert claims["role"] == role
        assert claims["sub"] == user_id

        verified = AuthService(repo).verify_token(result.token, now)
        assert verified.ok is True
        assert verified.role == role
