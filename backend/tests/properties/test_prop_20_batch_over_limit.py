"""Property 20：空批次边界整体拒绝且零写入。

现行批量接口不再恢复已废弃的 1000 行服务接口；保留有意义且仍生效的边界：
空账号批次和空学生批次都应返回 ``EMPTY_BATCH``。
"""

from __future__ import annotations

from datetime import datetime

import pytest
from fastapi import HTTPException
from hypothesis import given, settings, strategies as st

from app.api.deps import CurrentUser
from app.api.routes.classes import BatchStudentsRequest, batch_import_students
from app.api.routes.users import BatchCreateRequest, batch_create_users
from app.core.errors import ErrorCode
from app.models import User
from tests.support import fresh_repository, seed_scene


@pytest.mark.property
@settings(max_examples=100)
@given(_dummy=st.just(None))
def test_empty_user_batch_is_rejected_with_zero_created(_dummy: None) -> None:
    with fresh_repository() as repo:
        admin = CurrentUser(role="admin", account="admin", user_id="admin-id")
        with pytest.raises(HTTPException) as caught:
            batch_create_users(BatchCreateRequest(records=[]), admin, repo)
        assert caught.value.status_code == 400
        assert caught.value.detail["error_code"] == ErrorCode.EMPTY_BATCH.value
        assert repo.list_users() == []


@pytest.mark.property
@settings(max_examples=100)
@given(_dummy=st.just(None))
def test_empty_student_batch_is_rejected_with_zero_created(_dummy: None) -> None:
    with fresh_repository() as repo:
        scene = seed_scene(
            repo,
            now=datetime(2024, 1, 1, 12),
            teacher_account="teacher-fixture-account",
            student_id="existing-student",
        )
        teacher = CurrentUser(
            role="teacher",
            account=scene.teacher.account,
            user_id=scene.teacher.id,
            email_verified=True,
        )
        before = len(repo.list_users(roles=["student"]))
        with pytest.raises(HTTPException) as caught:
            batch_import_students(
                scene.clazz.id, BatchStudentsRequest(records=[]), teacher, repo
            )
        assert caught.value.status_code == 400
        assert caught.value.detail["error_code"] == ErrorCode.EMPTY_BATCH.value
        assert len(repo.list_users(roles=["student"])) == before
