"""课程/班级下拉数据的现用路由与 Repository 测试。"""

from __future__ import annotations

import pytest

from app.api.deps import CurrentUser
from app.api.routes.classes import list_classes
from app.api.routes.courses import list_courses
from app.db import create_all, create_db_engine, create_session_factory
from app.repository import Repository
from app.services.auth_service import AuthService


@pytest.fixture()
def repository() -> Repository:
    engine = create_db_engine()
    create_all(engine)
    session = create_session_factory(engine)()
    yield Repository(session)
    session.close()
    engine.dispose()


@pytest.fixture()
def teacher(repository: Repository) -> tuple[CurrentUser, str]:
    with repository.transaction():
        user = repository.create_user(role="teacher", account="t-001", password="teacher-pass")
    current = CurrentUser(role="teacher", account=user.account, user_id=user.id)
    return current, user.id


@pytest.mark.unit
def test_list_classes_empty_when_no_classes(repository: Repository, teacher) -> None:
    current, _ = teacher
    assert list_classes(current, repository) == []


@pytest.mark.unit
def test_list_classes_returns_only_current_teacher_classes(repository: Repository, teacher) -> None:
    current, teacher_id = teacher
    other = repository.create_user(role="teacher", account="t-002", password="teacher-pass")
    with repository.transaction():
        own_a = repository.create_class(
            school="清华大学", grade="2024级", major="计算机科学", teacher_id=teacher_id
        )
        own_b = repository.create_class(
            school="北京大学", grade="2023级", major="软件工程", teacher_id=teacher_id
        )
        repository.create_class(
            school="浙江大学", grade="2025级", major="人工智能", teacher_id=other.id
        )
    rows = list_classes(current, repository)
    assert {row["id"] for row in rows} == {own_a.id, own_b.id}
    assert all(row["teacherId"] == teacher_id for row in rows)


@pytest.mark.unit
def test_list_courses_is_scoped_to_teacher(repository: Repository, teacher) -> None:
    current, teacher_id = teacher
    other = repository.create_user(role="teacher", account="t-002", password="teacher-pass")
    with repository.transaction():
        class_a = repository.create_class(
            school="清华", grade="2026", major="软件", teacher_id=teacher_id
        )
        class_b = repository.create_class(
            school="北大", grade="2026", major="计算机", teacher_id=other.id
        )
        own = repository.create_course(
            semester="2026秋", name="软件工程", class_id=class_a.id, teacher_id=teacher_id
        )
        repository.create_course(
            semester="2026秋", name="操作系统", class_id=class_b.id, teacher_id=other.id
        )
    rows = list_courses(current, repository)
    assert [row["id"] for row in rows] == [own.id]
    assert rows[0]["name"] == "软件工程"
