"""作业截止时间与文件类型回归测试（隔离内存库、可控北京时间）。"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import get_repository, now_provider
from app.db import Base, create_session_factory
from app.main import create_app
from app.repository import Repository
from app.services.auth_service import AuthService
from app.services.password_service import hash_password

NOW = datetime(2026, 12, 14, 10, 0, tzinfo=timezone(timedelta(hours=8)))
PASSWORD = "pw123456"
FRONTEND_AND_LEGACY_TYPES = [
    ".md",
    ".pdf",
    ".docx",
    ".doc",
    ".xlsx",
    ".pptx",
    ".jpg",
    ".jpeg",
    ".png",
    ".zip",
    ".rar",
    ".7z",
    ".txt",
    ".py",
    ".java",
    ".c",
    ".cpp",
]


@pytest.fixture()
def repo() -> Iterator[Repository]:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    import app.models  # noqa: F401

    Base.metadata.create_all(engine)
    session = create_session_factory(engine)()
    try:
        yield Repository(session)
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def context(repo: Repository) -> dict[str, str]:
    with repo.transaction():
        teacher = repo.create_user(
            role="teacher",
            account="deadline-teacher",
            name="截止测试教师",
            email="deadline@example.com",
            password=hash_password(PASSWORD),
        )
        clazz = repo.create_class(
            school="清华",
            grade="2026",
            major="软件工程",
            teacher_id=teacher.id,
        )
        course = repo.create_course(
            semester="2026 秋",
            name="截止测试课程",
            class_id=clazz.id,
            teacher_id=teacher.id,
        )
    return {"teacher": teacher.id, "class": clazz.id, "course": course.id}


@pytest.fixture()
def client(repo: Repository, context: dict[str, str]) -> Iterator[TestClient]:
    app = create_app()
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[now_provider] = lambda: NOW
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def headers(repo: Repository) -> dict[str, str]:
    token = AuthService(repo).login("deadline-teacher", PASSWORD, NOW).token
    assert token
    return {"Authorization": f"Bearer {token}"}


def assignment_payload(
    course_id: str,
    deadline: str,
    *,
    title: str = "截止时间测试",
    allowed: list[str] | None = None,
) -> dict[str, object]:
    return {
        "title": title,
        "content": "正文",
        "courseId": course_id,
        "allowedFileTypes": allowed or [".pdf"],
        "maxFileSizeMB": 5,
        "deadline": deadline,
    }


def test_create_uses_injected_server_time_and_requires_strictly_future(
    client: TestClient, context: dict[str, str], headers: dict[str, str]
) -> None:
    equal = client.post(
        "/assignments",
        headers=headers,
        json=assignment_payload(context["course"], "2026-12-14T10:00:00+08:00"),
    )
    assert equal.status_code == 400
    assert equal.json()["detail"]["error_code"] == "INVALID_DEADLINE"

    before = client.post(
        "/assignments",
        headers=headers,
        json=assignment_payload(context["course"], "2026-12-14T09:59:59+08:00"),
    )
    assert before.status_code == 400
    assert before.json()["detail"]["error_code"] == "INVALID_DEADLINE"

    after = client.post(
        "/assignments",
        headers=headers,
        json=assignment_payload(context["course"], "2026-12-14T10:00:01+08:00"),
    )
    assert after.status_code == 200, after.text
    assert after.json()["deadline"] == "2026-12-14 10:00:01"


def test_create_normalizes_utc_and_other_offsets_to_beijing_time(
    client: TestClient, context: dict[str, str], headers: dict[str, str]
) -> None:
    utc_equal = client.post(
        "/assignments",
        headers=headers,
        json=assignment_payload(context["course"], "2026-12-14T02:00:00Z"),
    )
    assert utc_equal.status_code == 400
    assert utc_equal.json()["detail"]["error_code"] == "INVALID_DEADLINE"

    utc_after = client.post(
        "/assignments",
        headers=headers,
        json=assignment_payload(context["course"], "2026-12-14T02:00:01Z"),
    )
    assert utc_after.status_code == 200, utc_after.text
    assert utc_after.json()["deadline"] == "2026-12-14 10:00:01"

    negative_offset_after = client.post(
        "/assignments",
        headers=headers,
        json=assignment_payload(
            context["course"], "2026-12-13T21:00:01-05:00"
        ),
    )
    assert negative_offset_after.status_code == 200, negative_offset_after.text
    assert negative_offset_after.json()["deadline"] == "2026-12-14 10:00:01"

    naive_after = client.post(
        "/assignments",
        headers=headers,
        json=assignment_payload(context["course"], "2026-12-14T10:00:01"),
    )
    assert naive_after.status_code == 200, naive_after.text
    assert naive_after.json()["deadline"] == "2026-12-14 10:00:01"


def test_update_rejects_changed_deadline_not_strictly_future(
    client: TestClient, repo: Repository, context: dict[str, str], headers: dict[str, str]
) -> None:
    created = client.post(
        "/assignments",
        headers=headers,
        json=assignment_payload(context["course"], "2026-12-15T10:00:00+08:00"),
    )
    assert created.status_code == 200, created.text
    assignment_id = created.json()["id"]

    equal = client.put(
        f"/assignments/{assignment_id}",
        headers=headers,
        json=assignment_payload(context["course"], "2026-12-14T10:00:00+08:00"),
    )
    assert equal.status_code == 400
    assert equal.json()["detail"]["error_code"] == "INVALID_DEADLINE"
    stored = repo.get_assignment(assignment_id)
    assert stored is not None
    assert stored.deadline == datetime(2026, 12, 15, 10, 0)

    past = client.put(
        f"/assignments/{assignment_id}",
        headers=headers,
        json=assignment_payload(context["course"], "2026-12-14T09:59:59+08:00"),
    )
    assert past.status_code == 400
    assert past.json()["detail"]["error_code"] == "INVALID_DEADLINE"
    repo.session.refresh(stored)
    assert stored.deadline == datetime(2026, 12, 15, 10, 0)

    future = client.put(
        f"/assignments/{assignment_id}",
        headers=headers,
        json=assignment_payload(context["course"], "2026-12-14T10:00:01+08:00"),
    )
    assert future.status_code == 200, future.text
    assert future.json()["deadline"] == "2026-12-14 10:00:01"


def test_editing_old_assignment_without_changing_deadline_is_allowed(
    client: TestClient, repo: Repository, context: dict[str, str], headers: dict[str, str]
) -> None:
    with repo.transaction():
        old = repo.create_assignment(
            title="历史作业",
            course_id=context["course"],
            allowed_extensions=[".md", ".jpeg", ".7z", ".c"],
            max_file_size_mb=5,
            deadline=datetime(2026, 12, 1, 9, 30),
        )
    response = client.put(
        f"/assignments/{old.id}",
        headers=headers,
        json=assignment_payload(
            context["course"],
            "2026-12-01T09:30:00",
            title="历史作业仅改标题",
            allowed=[".md", ".jpeg", ".7z", ".c"],
        ),
    )
    assert response.status_code == 200, response.text
    assert response.json()["title"] == "历史作业仅改标题"
    assert response.json()["deadline"] == "2026-12-01 09:30:00"
    assert response.json()["allowedFileTypes"] == [".md", ".jpeg", ".7z", ".c"]


def test_allowed_types_include_c_and_keep_existing_custom_extensions(
    client: TestClient, context: dict[str, str], headers: dict[str, str]
) -> None:
    response = client.post(
        "/assignments",
        headers=headers,
        json=assignment_payload(
            context["course"],
            "2026-12-15T10:00:00+08:00",
            title="扩展名兼容",
            allowed=FRONTEND_AND_LEGACY_TYPES,
        ),
    )
    assert response.status_code == 200, response.text
    assert response.json()["allowedFileTypes"] == FRONTEND_AND_LEGACY_TYPES
