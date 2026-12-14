"""现用批量账号/学生导入路由的示例与边界测试。"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from app.api.deps import CurrentUser
from app.api.routes.classes import (
    BatchStudentsRequest,
    StudentPayload,
    batch_import_students,
)
from app.api.routes.users import BatchCreateRequest, UserPayload, batch_create_users
from app.core.errors import ErrorCode
from app.db import create_all, create_db_engine, create_session_factory
from app.repository import Repository


@pytest.fixture()
def repo() -> Iterator[Repository]:
    engine = create_db_engine()
    create_all(engine)
    session = create_session_factory(engine)()
    try:
        yield Repository(session)
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def admin() -> CurrentUser:
    return CurrentUser(role="admin", account="admin", user_id="admin-id")


@pytest.fixture()
def teacher_scene(repo: Repository) -> tuple[CurrentUser, str]:
    with repo.transaction():
        teacher = repo.create_user(role="teacher", account="teacher-fixture", password="teacher-pass")
        clazz = repo.create_class(school="S", grade="G", major="M", teacher_id=teacher.id)
    current = CurrentUser(role="teacher", account=teacher.account, user_id=teacher.id)
    return current, clazz.id


@pytest.mark.unit
def test_batch_create_users_empty_rejected(repo: Repository, admin: CurrentUser) -> None:
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as caught:
        batch_create_users(BatchCreateRequest(records=[]), admin, repo)
    assert caught.value.detail["error_code"] == ErrorCode.EMPTY_BATCH.value


@pytest.mark.unit
def test_batch_import_students_empty_rejected(repo: Repository, teacher_scene) -> None:
    from fastapi import HTTPException

    current, class_id = teacher_scene
    with pytest.raises(HTTPException) as caught:
        batch_import_students(class_id, BatchStudentsRequest(records=[]), current, repo)
    assert caught.value.detail["error_code"] == ErrorCode.EMPTY_BATCH.value


@pytest.mark.unit
def test_batch_create_users_reports_row_and_reason(repo: Repository, admin: CurrentUser) -> None:
    records = [
        UserPayload(role="teacher", account="valid-acc", name="有效", email="ok@example.com", password="valid-pass"),
        UserPayload(role="teacher", account="bad-acc", name="无效", email="not-an-email", password="valid-pass"),
    ]
    result = batch_create_users(BatchCreateRequest(records=records), admin, repo)
    assert result.success_count == 1
    assert result.failure_count == 1
    assert result.failures[0].row_id == 1
    assert result.failures[0].reason == ErrorCode.INVALID_EMAIL_FORMAT.value
    assert repo.get_user_by_account("valid-acc") is not None
    assert repo.get_user_by_account("bad-acc") is None


@pytest.mark.unit
def test_batch_create_users_duplicate_within_batch(repo: Repository, admin: CurrentUser) -> None:
    records = [
        UserPayload(role="teacher", account="dup", name="一", email="first@example.com", password="valid-pass"),
        UserPayload(role="teacher", account="dup", name="二", email="second@example.com", password="valid-pass"),
    ]
    result = batch_create_users(BatchCreateRequest(records=records), admin, repo)
    assert result.success_count == 1
    assert result.failure_count == 1
    assert result.failures[0].row_id == 1
    assert result.failures[0].reason == ErrorCode.DUPLICATE_ACCOUNT.value


@pytest.mark.unit
def test_batch_import_students_missing_field_uses_student_id(repo: Repository, teacher_scene) -> None:
    current, class_id = teacher_scene
    records = [
        StudentPayload(studentId="S001", name="Alice", email="alice@example.com", password="valid-pass"),
        StudentPayload(studentId="S002", name="   ", email="bob@example.com", password="valid-pass"),
    ]
    result = batch_import_students(class_id, BatchStudentsRequest(records=records), current, repo)
    assert result.success_count == 1
    assert result.failure_count == 1
    assert result.failures[0].row_id == "S002"
    assert result.failures[0].reason == ErrorCode.MISSING_REQUIRED_FIELD.value


@pytest.mark.unit
def test_batch_import_students_duplicate_id_within_batch(repo: Repository, teacher_scene) -> None:
    current, class_id = teacher_scene
    records = [
        StudentPayload(studentId="DUP01", name="Alice", email="alice@example.com", password="valid-pass"),
        StudentPayload(studentId="DUP01", name="Bob", email="bob@example.com", password="valid-pass"),
    ]
    result = batch_import_students(class_id, BatchStudentsRequest(records=records), current, repo)
    assert result.success_count == 1
    assert result.failure_count == 1
    assert result.failures[0].row_id == "DUP01"
    assert result.failures[0].reason == ErrorCode.DUPLICATE_STUDENT_ID.value
