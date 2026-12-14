"""现用班级创建路由的示例/边界测试。"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.api.deps import CurrentUser
from app.api.routes.classes import ClassPayload, create_class
from app.core.errors import ErrorCode
from app.db import create_all, create_db_engine, create_session_factory
from app.repository import Repository

CLASS_FIELD_MAX_LENGTH = 50


@pytest.fixture()
def repository() -> Repository:
    engine = create_db_engine()
    create_all(engine)
    session = create_session_factory(engine)()
    yield Repository(session)
    session.close()
    engine.dispose()


@pytest.fixture()
def teacher(repository: Repository) -> CurrentUser:
    with repository.transaction():
        user = repository.create_user(role="teacher", account="t-001", password="teacher-pass")
    return CurrentUser(role="teacher", account=user.account, user_id=user.id)


@pytest.mark.unit
def test_create_class_success_returns_class_id(
    repository: Repository, teacher: CurrentUser
) -> None:
    payload = create_class(
        ClassPayload(school="清华大学", grade="2024级", major="计算机科学"),
        teacher,
        repository,
    )
    assert payload["id"]
    created = repository.get_class(payload["id"])
    assert created is not None
    assert created.school == "清华大学"
    assert created.grade == "2024级"
    assert created.major == "计算机科学"
    assert created.teacher_id == teacher.user_id


@pytest.mark.unit
@pytest.mark.parametrize(
    ("school", "grade", "major"),
    [("", "2024", "计算机"), ("清华大学", "   ", "计算机"), ("清华大学", "2024", "")],
)
def test_create_class_missing_required_field(
    repository: Repository, teacher: CurrentUser, school: str, grade: str, major: str
) -> None:
    with pytest.raises(HTTPException) as caught:
        create_class(ClassPayload(school=school, grade=grade, major=major), teacher, repository)
    assert caught.value.detail["error_code"] == ErrorCode.MISSING_REQUIRED_FIELD.value
    assert repository.list_classes() == []


@pytest.mark.unit
@pytest.mark.parametrize("field", ["school", "grade", "major"])
def test_create_class_field_too_long(
    repository: Repository, teacher: CurrentUser, field: str
) -> None:
    values = {"school": "清华大学", "grade": "2024", "major": "计算机"}
    values[field] = "a" * (CLASS_FIELD_MAX_LENGTH + 1)
    with pytest.raises(HTTPException) as caught:
        create_class(ClassPayload(**values), teacher, repository)
    assert caught.value.detail["error_code"] == ErrorCode.FIELD_TOO_LONG.value
    assert repository.list_classes() == []


@pytest.mark.unit
def test_create_class_field_at_limit_succeeds(
    repository: Repository, teacher: CurrentUser
) -> None:
    at_limit = "a" * CLASS_FIELD_MAX_LENGTH
    payload = create_class(
        ClassPayload(school=at_limit, grade=at_limit, major=at_limit), teacher, repository
    )
    assert payload["id"]
