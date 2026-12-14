"""管理员与教师重置指定用户密码集成测试。"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import get_repository, now_provider
from app.db import Base, create_session_factory
from app.main import create_app
from app.repository import Repository
from app.services.password_service import hash_password, is_argon2id_hash, verify_password

NOW = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)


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
def client(repo: Repository) -> Iterator[TestClient]:
    app = create_app()
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[now_provider] = lambda: NOW
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _login_staff(client: TestClient, account: str, password: str) -> str:
    res = client.post(
        "/auth/login/teacher",
        json={"account": account, "password": password},
    )
    assert res.status_code == 200, res.text
    return res.json()["access_token"]


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _seed_users(repo: Repository):
    with repo.transaction():
        admin = repo.create_user(
            role="admin",
            account="admin_a",
            name="管理员甲",
            email="admin_a@example.com",
            password=hash_password("Admin@123"),
        )
        teacher1 = repo.create_user(
            role="teacher",
            account="teacher_1",
            name="教师一",
            email="teacher_1@example.com",
            password=hash_password("Teacher@123"),
        )
        teacher2 = repo.create_user(
            role="teacher",
            account="teacher_2",
            name="教师二",
            email="teacher_2@example.com",
            password=hash_password("Teacher@456"),
        )
        cls1 = repo.create_class(
            school="测试大学",
            grade="2025级",
            major="软件工程",
            teacher_id=teacher1.id,
        )
        cls2 = repo.create_class(
            school="测试大学",
            grade="2025级",
            major="计算机科学",
            teacher_id=teacher2.id,
        )
        stu1 = repo.create_user(
            role="student",
            account="20250001",
            name="学生甲",
            email="stu1@example.com",
            password=hash_password("Stu@12345"),
            student_id="20250001",
            class_id=cls1.id,
        )
        stu2 = repo.create_user(
            role="student",
            account="20250002",
            name="学生乙",
            email="stu2@example.com",
            password=hash_password("Stu@67890"),
            student_id="20250002",
            class_id=cls2.id,
        )
    return admin, teacher1, teacher2, stu1, stu2


def test_admin_resets_teacher_password_and_revokes_sessions(
    client: TestClient, repo: Repository
) -> None:
    admin, teacher1, _teacher2, _stu1, _stu2 = _seed_users(repo)
    admin_token = _login_staff(client, admin.account, "Admin@123")
    teacher_token = _login_staff(client, teacher1.account, "Teacher@123")

    # 确认教师旧令牌有效
    assert client.get("/me", headers=_headers(teacher_token)).status_code == 200

    res = client.post(
        f"/users/{teacher1.id}/reset-password",
        json={"newPassword": "NewTeacher@999"},
        headers=_headers(admin_token),
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "ok"
    assert body["revokedSessions"] == 1
    assert "NewTeacher@999" not in res.text

    # 旧令牌立即失效
    assert client.get("/me", headers=_headers(teacher_token)).status_code == 401
    # 旧密码无法登录，新密码可以登录
    assert (
        client.post(
            "/auth/login/teacher",
            json={"account": teacher1.account, "password": "Teacher@123"},
        ).status_code
        == 401
    )
    new_token = _login_staff(client, teacher1.account, "NewTeacher@999")
    assert client.get("/me", headers=_headers(new_token)).status_code == 200

    refreshed = repo.get_user(teacher1.id)
    assert refreshed is not None
    assert is_argon2id_hash(refreshed.password)
    assert verify_password("NewTeacher@999", refreshed.password)


def test_admin_resets_self_keeps_current_session_alive(
    client: TestClient, repo: Repository
) -> None:
    admin, *_ = _seed_users(repo)
    token1 = _login_staff(client, admin.account, "Admin@123")
    token2 = _login_staff(client, admin.account, "Admin@123")

    res = client.post(
        f"/users/{admin.id}/reset-password",
        json={"newPassword": "AdminNew@777"},
        headers=_headers(token1),
    )
    assert res.status_code == 200, res.text
    payload = res.json()
    assert payload["revokedSessions"] == 2
    rotated_token = payload["access_token"]
    assert isinstance(rotated_token, str) and rotated_token

    # 旧令牌全部失效，但返回的新令牌可直接续期使用
    assert client.get("/me", headers=_headers(token1)).status_code == 401
    assert client.get("/me", headers=_headers(token2)).status_code == 401
    assert client.get("/me", headers=_headers(rotated_token)).status_code == 200
    assert _login_staff(client, admin.account, "AdminNew@777")


def test_teacher_resets_own_student_and_blocked_for_other_class_and_staff(
    client: TestClient, repo: Repository
) -> None:
    admin, teacher1, teacher2, stu1, stu2 = _seed_users(repo)
    admin_token = _login_staff(client, admin.account, "Admin@123")
    teacher1_token = _login_staff(client, teacher1.account, "Teacher@123")

    # 教师不能调用教职工重置接口
    forbidden_staff = client.post(
        f"/users/{teacher2.id}/reset-password",
        json={"newPassword": "Other@999"},
        headers=_headers(teacher1_token),
    )
    assert forbidden_staff.status_code == 403

    # 教师不能重置其他教师班级的学生密码
    forbidden_other_stu = client.post(
        f"/students/{stu2.id}/reset-password",
        json={"newPassword": "OtherStu@999"},
        headers=_headers(teacher1_token),
    )
    assert forbidden_other_stu.status_code == 403

    # 教师可以重置自己班级的学生密码
    ok_res = client.post(
        f"/students/{stu1.id}/reset-password",
        json={"newPassword": "ResetStu@2026"},
        headers=_headers(teacher1_token),
    )
    assert ok_res.status_code == 200, ok_res.text
    assert ok_res.json()["status"] == "ok"
    refreshed_stu1 = repo.get_user(stu1.id)
    assert refreshed_stu1 is not None
    assert verify_password("ResetStu@2026", refreshed_stu1.password)

    # 管理员可以重置任意班级的学生密码
    admin_stu_res = client.post(
        f"/students/{stu2.id}/reset-password",
        json={"newPassword": "AdminReset@2026"},
        headers=_headers(admin_token),
    )
    assert admin_stu_res.status_code == 200, admin_stu_res.text
    refreshed_stu2 = repo.get_user(stu2.id)
    assert refreshed_stu2 is not None
    assert verify_password("AdminReset@2026", refreshed_stu2.password)


def test_reset_password_validation_errors(
    client: TestClient, repo: Repository
) -> None:
    admin, teacher1, _teacher2, stu1, _stu2 = _seed_users(repo)
    admin_token = _login_staff(client, admin.account, "Admin@123")

    short_staff = client.post(
        f"/users/{teacher1.id}/reset-password",
        json={"newPassword": "12345"},
        headers=_headers(admin_token),
    )
    assert short_staff.status_code == 400

    short_student = client.post(
        f"/students/{stu1.id}/reset-password",
        json={"newPassword": "   "},
        headers=_headers(admin_token),
    )
    assert short_student.status_code == 400

    # 用教职工接口重置学生应拒绝
    wrong_type = client.post(
        f"/users/{stu1.id}/reset-password",
        json={"newPassword": "Valid@123"},
        headers=_headers(admin_token),
    )
    assert wrong_type.status_code == 400
