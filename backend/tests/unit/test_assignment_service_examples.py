"""现用课程下拉与作业创建默认值测试。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.api.deps import CurrentUser
from app.api.routes.assignments import AssignmentPayload, create_assignment
from app.api.routes.courses import list_courses
from app.db import create_all, create_db_engine, create_session_factory
from app.repository import Repository

NOW = datetime(2024, 1, 1, 12, 0, 0)
FUTURE_DEADLINE = NOW + timedelta(days=1)


@pytest.fixture()
def repository() -> Repository:
    engine = create_db_engine()
    create_all(engine)
    session = create_session_factory(engine)()
    yield Repository(session)
    session.close()
    engine.dispose()


@pytest.fixture()
def teacher_course(repository: Repository) -> tuple[CurrentUser, str]:
    with repository.transaction():
        teacher = repository.create_user(role="teacher", account="t-001", password="teacher-pass")
        clazz = repository.create_class(
            school="清华大学", grade="2024级", major="计算机科学", teacher_id=teacher.id
        )
        course = repository.create_course(
            semester="2024秋", name="软件工程", class_id=clazz.id, teacher_id=teacher.id
        )
    current = CurrentUser(role="teacher", account=teacher.account, user_id=teacher.id)
    return current, course.id


@pytest.mark.unit
def test_list_courses_empty_returns_empty_list(repository: Repository, teacher_course) -> None:
    current, _ = teacher_course
    with repository.transaction():
        for course in repository.list_courses(teacher_id=current.user_id):
            repository.delete_course(course.id)
    assert list_courses(current, repository) == []


@pytest.mark.unit
def test_list_courses_returns_existing_courses(repository: Repository, teacher_course) -> None:
    current, course_id = teacher_course
    rows = list_courses(current, repository)
    assert [row["id"] for row in rows] == [course_id]
    assert rows[0]["name"] == "软件工程"
    assert rows[0]["semester"] == "2024秋"


@pytest.mark.unit
def test_create_assignment_default_max_file_size_is_20mb(
    repository: Repository, teacher_course
) -> None:
    current, course_id = teacher_course
    payload = create_assignment(
        AssignmentPayload(
            title="第一次作业",
            content="请提交实验报告",
            courseId=course_id,
            allowedFileTypes=[".pdf"],
            deadline=FUTURE_DEADLINE,
        ),
        current,
        repository,
        now=NOW,
    )
    stored = repository.get_assignment(payload["id"])
    assert stored is not None
    assert stored.max_file_size_mb == 20


@pytest.mark.unit
def test_create_assignment_explicit_max_file_size_is_preserved(
    repository: Repository, teacher_course
) -> None:
    current, course_id = teacher_course
    payload = create_assignment(
        AssignmentPayload(
            title="第二次作业",
            content="提交源码压缩包",
            courseId=course_id,
            allowedFileTypes=[".zip"],
            maxFileSizeMB=10,
            deadline=FUTURE_DEADLINE,
        ),
        current,
        repository,
        now=NOW,
    )
    stored = repository.get_assignment(payload["id"])
    assert stored is not None
    assert stored.max_file_size_mb == 10
    assert stored.allowed_extensions == [".zip"]
