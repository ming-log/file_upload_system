"""API 认证依赖测试：当前小写角色、数据库复查与 Asia/Shanghai 时钟。"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.api.deps import (
    CurrentUser,
    get_auth_service,
    get_current_user,
    get_repository,
    now_provider,
    require_roles,
)
from app.api.middleware import parse_bearer_token
from app.db import create_all, create_db_engine, create_session_factory
from app.repository import Repository
from app.services.auth_service import AuthService

NOW = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


@pytest.mark.unit
@pytest.mark.parametrize(
    "header,expected",
    [
        ("Bearer abc.def.ghi", "abc.def.ghi"),
        ("bearer abc", "abc"),
        ("BEARER xyz", "xyz"),
        ("Bearer    spaced", "spaced"),
        (None, None),
        ("", None),
        ("Bearer", None),
        ("Bearer    ", None),
        ("Token abc", None),
        ("abc.def.ghi", None),
    ],
)
def test_parse_bearer_token(header, expected) -> None:
    assert parse_bearer_token(header) == expected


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
def client(repo: Repository) -> Iterator[TestClient]:
    app = FastAPI()

    @app.get("/me")
    def read_me(user: CurrentUser = Depends(get_current_user)) -> dict[str, object]:
        return {
            "role": user.role,
            "account": user.account,
            "user_id": user.user_id,
        }

    @app.get("/teacher-only")
    def teacher_only(user: CurrentUser = Depends(require_roles("teacher"))) -> dict[str, str]:
        return {"role": user.role, "account": user.account}

    @app.get("/staff-only")
    def staff_only(user: CurrentUser = Depends(require_roles("admin", "teacher"))) -> dict[str, str]:
        return {"role": user.role, "account": user.account}

    app.dependency_overrides[get_auth_service] = lambda: AuthService(repo)
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[now_provider] = lambda: NOW
    with TestClient(app) as test_client:
        yield test_client


def _issue_token(repo: Repository, *, role: str, account: str) -> str:
    with repo.transaction():
        if role == "student":
            teacher = repo.create_user(role="teacher", account="fixture-teacher", password="pw")
            clazz = repo.create_class(
                school="S", grade="G", major="M", teacher_id=teacher.id
            )
            repo.create_user(
                role="student",
                account=account,
                email="u@example.com",
                password="pw",
                student_id=account,
                class_id=clazz.id,
            )
        else:
            repo.create_user(role=role, account=account, email="u@example.com", password="pw")

    if role == "student":
        login = AuthService(repo).login_student("S", account, "pw", NOW)
    else:
        login = AuthService(repo).login(account, "pw", NOW)
    assert login.ok is True and login.token is not None
    return login.token


@pytest.mark.unit
@pytest.mark.parametrize("role", ["admin", "teacher", "student"])
def test_valid_token_injects_current_user(
    client: TestClient, repo: Repository, role: str
) -> None:
    token = _issue_token(repo, role=role, account="alice")
    resp = client.get("/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert resp.json()["role"] == role
    assert resp.json()["account"] == "alice"
    assert resp.json()["user_id"]


@pytest.mark.unit
def test_missing_token_returns_401(client: TestClient) -> None:
    resp = client.get("/me")
    assert resp.status_code == 401
    assert resp.json()["detail"]["error_code"] == "UNAUTHENTICATED"


@pytest.mark.unit
@pytest.mark.parametrize(
    "header", ["Bearer not-a-jwt", "Token abc", "Bearer ", "Bearer abc.def.ghi"]
)
def test_invalid_token_returns_401(client: TestClient, header: str) -> None:
    resp = client.get("/me", headers={"Authorization": header})
    assert resp.status_code == 401
    assert resp.json()["detail"]["error_code"] == "UNAUTHENTICATED"


@pytest.mark.unit
def test_expired_token_returns_401(repo: Repository) -> None:
    app = FastAPI()

    @app.get("/me")
    def read_me(user: CurrentUser = Depends(get_current_user)) -> dict[str, str]:
        return {"role": user.role, "account": user.account}

    token = _issue_token(repo, role="teacher", account="bob")
    app.dependency_overrides[get_auth_service] = lambda: AuthService(repo)
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[now_provider] = lambda: NOW + timedelta(hours=1)
    with TestClient(app) as test_client:
        resp = test_client.get("/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401
    assert resp.json()["detail"]["error_code"] == "UNAUTHENTICATED"


@pytest.mark.unit
def test_require_roles_allows_matching_role(client: TestClient, repo: Repository) -> None:
    token = _issue_token(repo, role="teacher", account="teach")
    resp = client.get("/teacher-only", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert resp.json()["role"] == "teacher"


@pytest.mark.unit
def test_require_roles_rejects_other_role_with_403(
    client: TestClient, repo: Repository
) -> None:
    token = _issue_token(repo, role="student", account="stud")
    resp = client.get("/teacher-only", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 403
    assert resp.json()["detail"]["error_code"] == "FORBIDDEN"


@pytest.mark.unit
def test_require_roles_missing_token_returns_401(client: TestClient) -> None:
    resp = client.get("/teacher-only")
    assert resp.status_code == 401
    assert resp.json()["detail"]["error_code"] == "UNAUTHENTICATED"


@pytest.mark.unit
def test_require_roles_supports_multiple_roles(client: TestClient, repo: Repository) -> None:
    token = _issue_token(repo, role="admin", account="root")
    resp = client.get("/staff-only", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert resp.json()["role"] == "admin"


@pytest.mark.unit
def test_now_provider_returns_aware_china_time() -> None:
    now = now_provider()
    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(hours=8)
