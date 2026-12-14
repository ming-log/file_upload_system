"""现行 FastAPI 路由集成测试（无真实数据库/SMTP/MinIO）。"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.adapters.email_service import EmailService
from app.adapters.storage_service import FakeStorageService
from app.api.deps import get_email_service, get_repository, get_storage_service, now_provider
from app.db import create_all, create_db_engine, create_session_factory
from app.main import create_app
from app.repository import Repository
from app.services.auth_service import AuthService

FUTURE_DEADLINE = "2999-01-01T00:00:00"
NOW = datetime(2024, 1, 1, 12)


async def _noop_sender(recipient: str, body: str) -> None:
    return None


@pytest.fixture()
def repo() -> Iterator[Repository]:
    engine = create_db_engine("sqlite+pysqlite:///:memory:")
    create_all(engine)
    session = create_session_factory(engine)()
    try:
        yield Repository(session)
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def storage() -> FakeStorageService:
    return FakeStorageService()


@pytest.fixture()
def client(repo: Repository, storage: FakeStorageService) -> Iterator[TestClient]:
    app = create_app()
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_storage_service] = lambda: storage
    app.dependency_overrides[get_email_service] = lambda: EmailService(sender=_noop_sender)
    app.dependency_overrides[now_provider] = lambda: NOW
    with TestClient(app) as test_client:
        yield test_client


def _seed_teacher(repo: Repository, *, account: str = "teacher", password: str = "teacher-pass"):
    with repo.transaction():
        return repo.create_user(
            role="teacher",
            account=account,
            name="教师",
            email=f"{account}@example.com",
            password=password,
        )


def _teacher_token(repo: Repository, account: str = "teacher", password: str = "teacher-pass") -> str:
    result = AuthService(repo).login(account, password, NOW)
    assert result.ok and result.token is not None
    return result.token


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_structure(client: TestClient, token: str) -> tuple[str, str, str]:
    class_response = client.post(
        "/classes",
        headers=_auth(token),
        json={"school": "清华大学", "grade": "2024", "major": "CS"},
    )
    assert class_response.status_code == 200, class_response.text
    class_id = class_response.json()["id"]
    course_response = client.post(
        "/courses",
        headers=_auth(token),
        json={"semester": "2024秋", "name": "软件工程", "classId": class_id},
    )
    assert course_response.status_code == 200, course_response.text
    course_id = course_response.json()["id"]
    assignment_response = client.post(
        "/assignments",
        headers=_auth(token),
        json={
            "title": "第一次作业",
            "content": "请提交报告",
            "courseId": course_id,
            "allowedFileTypes": [".pdf"],
            "maxFileSizeMB": 5,
            "deadline": FUTURE_DEADLINE,
        },
    )
    assert assignment_response.status_code == 200, assignment_response.text
    return class_id, course_id, assignment_response.json()["id"]


def _seed_student(repo: Repository, class_id: str, *, student_id: str = "S001", school: str = "清华大学"):
    with repo.transaction():
        student = repo.create_user(
            role="student",
            account=student_id,
            name="学生",
            email="student@example.com",
            password="student-pass",
            student_id=student_id,
            class_id=class_id,
        )
        student.email_verified = True
    result = AuthService(repo).login_student(school, student_id, "student-pass", NOW)
    assert result.ok and result.token is not None
    return student, result.token


@pytest.mark.integration
def test_teacher_login_success_returns_token_and_sanitized_user(
    client: TestClient, repo: Repository
) -> None:
    _seed_teacher(repo)
    response = client.post(
        "/auth/login/teacher", json={"account": "teacher", "password": "teacher-pass"}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["access_token"]
    assert body["token_type"] == "bearer"
    assert body["user"]["role"] == "teacher"
    assert body["user"]["account"] == "teacher"
    assert "password" not in body["user"]


@pytest.mark.integration
def test_teacher_login_wrong_password_maps_to_401(client: TestClient, repo: Repository) -> None:
    _seed_teacher(repo)
    response = client.post(
        "/auth/login/teacher", json={"account": "teacher", "password": "wrong"}
    )
    assert response.status_code == 401
    assert response.json()["detail"]["error_code"] == "INVALID_CREDENTIALS"


@pytest.mark.integration
def test_protected_route_without_token_returns_401(client: TestClient) -> None:
    response = client.get("/classes")
    assert response.status_code == 401
    assert response.json()["detail"]["error_code"] == "UNAUTHENTICATED"


@pytest.mark.integration
def test_role_gated_route_returns_403_for_student(client: TestClient, repo: Repository) -> None:
    teacher = _seed_teacher(repo)
    token = _teacher_token(repo)
    class_id, _, _ = _create_structure(client, token)
    _, student_token = _seed_student(repo, class_id, student_id="S001")
    response = client.post(
        "/classes",
        headers=_auth(student_token),
        json={"school": "清华", "grade": "2024", "major": "CS"},
    )
    assert response.status_code == 403
    assert response.json()["detail"]["error_code"] == "FORBIDDEN"


@pytest.mark.integration
def test_create_class_course_assignment_happy_path(client: TestClient, repo: Repository) -> None:
    _seed_teacher(repo)
    token = _teacher_token(repo)
    class_id, course_id, assignment_id = _create_structure(client, token)
    assert class_id and course_id and assignment_id
    assignment = repo.get_assignment(assignment_id)
    assert assignment is not None
    assert assignment.course_id == course_id


@pytest.mark.integration
def test_create_assignment_invalid_deadline_maps_to_400(client: TestClient, repo: Repository) -> None:
    _seed_teacher(repo)
    token = _teacher_token(repo)
    _, course_id, _ = _create_structure(client, token)
    response = client.post(
        "/assignments",
        headers=_auth(token),
        json={
            "title": "过期作业",
            "content": "",
            "courseId": course_id,
            "allowedFileTypes": [".pdf"],
            "maxFileSizeMB": 5,
            "deadline": "2000-01-01T00:00:00",
        },
    )
    assert response.status_code == 400
    assert response.json()["detail"]["error_code"] == "INVALID_DEADLINE"


@pytest.mark.integration
def test_student_submission_happy_path_returns_current_payload(
    client: TestClient, repo: Repository, storage: FakeStorageService
) -> None:
    _seed_teacher(repo)
    token = _teacher_token(repo)
    class_id, _, assignment_id = _create_structure(client, token)
    _, student_token = _seed_student(repo, class_id)
    response = client.post(
        f"/assignments/{assignment_id}/submissions",
        headers=_auth(student_token),
        files=[("files", ("report.pdf", b"hello world", "application/pdf"))],
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"]
    assert body["files"][0]["name"] == "report.pdf"
    assert storage.save_call_count == 1
    assert len(storage.objects) == 1


@pytest.mark.integration
def test_student_submission_wrong_extension_maps_to_400(
    client: TestClient, repo: Repository
) -> None:
    _seed_teacher(repo)
    token = _teacher_token(repo)
    class_id, _, assignment_id = _create_structure(client, token)
    _, student_token = _seed_student(repo, class_id)
    response = client.post(
        f"/assignments/{assignment_id}/submissions",
        headers=_auth(student_token),
        files=[("files", ("malware.exe", b"hello world", "application/octet-stream"))],
    )
    assert response.status_code == 400
    assert response.json()["detail"]["error_code"] == "EXTENSION_NOT_ALLOWED"


@pytest.mark.integration
def test_student_submission_storage_failure_maps_to_502(
    client: TestClient, repo: Repository, storage: FakeStorageService
) -> None:
    _seed_teacher(repo)
    token = _teacher_token(repo)
    class_id, _, assignment_id = _create_structure(client, token)
    _, student_token = _seed_student(repo, class_id)
    storage.set_mode(fail=True)
    response = client.post(
        f"/assignments/{assignment_id}/submissions",
        headers=_auth(student_token),
        files=[("files", ("report.pdf", b"hello world", "application/pdf"))],
    )
    assert response.status_code == 502
    assert response.json()["detail"]["error_code"] == "STORAGE_FAILED"
    assert storage.save_call_count == 1
    assert repo.list_submissions(assignment_id=assignment_id) == []
