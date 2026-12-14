"""Property 19：批量创建账号和批量导入学生均满足 success + failure == 总数。"""

from __future__ import annotations

from datetime import datetime

import pytest
from hypothesis import given, settings, strategies as st

from app.api.deps import CurrentUser
from app.api.routes.classes import (
    BatchStudentsRequest,
    StudentPayload,
    batch_import_students,
)
from app.api.routes.users import BatchCreateRequest, UserPayload, batch_create_users
from tests.support import fresh_repository, seed_scene

_email = st.builds(
    lambda local, domain: f"{local}@{domain}.com",
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=5),
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=5),
)
_password = st.one_of(st.just("valid-pass"), st.just("123"), st.just(""))
_account = st.sampled_from(["a", "b", "c", "dup", "", " "])


@st.composite
def _user_records(draw: st.DrawFn) -> UserPayload:
    return UserPayload(
        role=draw(st.sampled_from(["admin", "teacher", "root", ""])),
        account=draw(_account),
        name="批量用户",
        email=draw(st.one_of(_email, st.sampled_from(["", "bad-email"]))),
        password=draw(_password),
    )


@st.composite
def _student_records(draw: st.DrawFn) -> StudentPayload:
    return StudentPayload(
        studentId=draw(_account),
        name=draw(st.one_of(st.just("学生"), st.just(" "))),
        email=draw(st.one_of(_email, st.just(""), st.just("bad-email"))),
        password=draw(_password),
    )


@pytest.mark.property
@settings(max_examples=100)
@given(records=st.lists(_user_records(), min_size=1, max_size=4))
def test_batch_create_users_count_is_conserved(records: list[UserPayload]) -> None:
    with fresh_repository() as repo:
        admin = CurrentUser(role="admin", account="admin", user_id="admin-id")
        result = batch_create_users(BatchCreateRequest(records=records), admin, repo)
        assert result.success_count + result.failure_count == len(records)
        assert result.failure_count == len(result.failures)


@pytest.mark.property
@settings(max_examples=100)
@given(records=st.lists(_student_records(), min_size=1, max_size=3))
def test_batch_import_students_count_is_conserved(
    records: list[StudentPayload],
) -> None:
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
        result = batch_import_students(
            scene.clazz.id, BatchStudentsRequest(records=records), teacher, repo
        )
        assert result.success_count + result.failure_count == len(records)
        assert result.failure_count == len(result.failures)
