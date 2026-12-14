"""学生可选邮箱与“验证成功后才换绑”的当前流程测试。"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.adapters.email_service import EmailService
from app.api.deps import (
    get_email_service,
    get_email_verification_service,
    get_repository,
    now_provider,
)
from app.db import create_all, create_db_engine, create_session_factory
from app.main import create_app
from app.repository import Repository
from app.services.auth_service import AuthService
from app.services.email_verification_service import EmailVerificationService
from app.services.password_service import is_argon2id_hash, verify_password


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
def sent_messages() -> list[tuple[str, str]]:
    return []


@pytest.fixture()
def verification() -> EmailVerificationService:
    return EmailVerificationService()


@pytest.fixture()
def client(
    repo: Repository,
    sent_messages: list[tuple[str, str]],
    verification: EmailVerificationService,
) -> Iterator[TestClient]:
    async def sender(recipient: str, body: str) -> None:
        sent_messages.append((recipient, body))

    app = create_app()
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_email_service] = lambda: EmailService(sender=sender)
    app.dependency_overrides[get_email_verification_service] = lambda: verification
    with TestClient(app) as test_client:
        yield test_client


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _teacher_token_and_class(repo: Repository) -> tuple[str, str]:
    with repo.transaction():
        teacher = repo.create_user(
            role="teacher",
            account="teacher",
            name="Teacher",
            email="teacher@example.com",
            password="teacher-pass",
        )
        clazz = repo.create_class(
            school="清华", grade="2026", major="软件工程", teacher_id=teacher.id
        )
    token = AuthService(repo).login("teacher", "teacher-pass", now_provider()).token
    assert token is not None
    return token, clazz.id


@pytest.mark.integration
def test_create_student_allows_empty_email(client: TestClient, repo: Repository) -> None:
    token, class_id = _teacher_token_and_class(repo)
    response = client.post(
        f"/classes/{class_id}/students",
        headers=_auth(token),
        json={"studentId": "S001", "name": "张三", "email": "", "password": "student-pass"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["email"] == ""
    assert body["emailVerified"] is False
    stored = repo.get_student_by_school_and_id("清华", "S001")
    assert stored is not None
    assert stored.email is None
    assert is_argon2id_hash(stored.password)


@pytest.mark.integration
def test_create_student_rejects_invalid_non_empty_email(
    client: TestClient, repo: Repository
) -> None:
    token, class_id = _teacher_token_and_class(repo)
    response = client.post(
        f"/classes/{class_id}/students",
        headers=_auth(token),
        json={"studentId": "S001", "name": "张三", "email": "bad-email", "password": "student-pass"},
    )
    assert response.status_code == 400
    assert response.json()["detail"]["error_code"] == "INVALID_EMAIL_FORMAT"


@pytest.mark.integration
def test_student_send_code_binds_email_only_after_verification(
    client: TestClient,
    repo: Repository,
    sent_messages: list[tuple[str, str]],
    verification: EmailVerificationService,
) -> None:
    with repo.transaction():
        teacher = repo.create_user(role="teacher", account="teacher", password="teacher-pass")
        clazz = repo.create_class(
            school="清华", grade="2026", major="软件工程", teacher_id=teacher.id
        )
        student = repo.create_user(
            role="student",
            account="S001",
            name="张三",
            email=None,
            password="student-pass",
            student_id="S001",
            class_id=clazz.id,
        )
    token = AuthService(repo).login_student("清华", "S001", "student-pass", now_provider()).token
    assert token is not None

    sent = client.post(
        "/auth/email/send-code",
        headers=_auth(token),
        json={"email": "student@example.com"},
    )
    assert sent.status_code == 200, sent.text
    assert sent.json()["email"] == "s***@example.com"
    assert [recipient for recipient, _ in sent_messages] == ["student@example.com"]
    repo.session.refresh(student)
    assert student.email is None
    assert student.email_verified is False

    code = verification._store[student.id].code
    verified = client.post(
        "/auth/email/verify",
        headers=_auth(token),
        json={"code": code, "newPassword": "changed-pass"},
    )
    assert verified.status_code == 200, verified.text
    repo.session.refresh(student)
    assert student.email == "student@example.com"
    assert student.email_verified is True
    assert is_argon2id_hash(student.password)
    assert verify_password("changed-pass", student.password)
