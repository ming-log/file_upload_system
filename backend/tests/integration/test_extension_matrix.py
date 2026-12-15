"""扩展版全路由权限矩阵与脱敏可观测性回归。

所有用例只使用当前进程内的临时 SQLite、假存储和假邮件。路由矩阵覆盖
OpenAPI 中收录的每一个方法/路径组合；新增路由若未纳入矩阵会直接失败。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine

from app.adapters.email_service import EmailService
from app.adapters.storage_service import FakeStorageService
from app.api.deps import (
    get_email_service,
    get_repository,
    get_storage_service,
    now_provider,
)
from app.db import create_all, create_db_engine, create_session_factory
from app.main import create_app
from app.repository import Repository
from app.services.auth_service import AuthService
from app.services.password_service import hash_password
from app.telemetry import TelemetryState, _EventLoopLagSampler

NOW = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
PASSWORD = "Matrix#2026"
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

PUBLIC = frozenset(
    {"anonymous", "admin", "teacher_a", "teacher_b", "student_a", "student_b", "unverified"}
)
ANY_AUTH = PUBLIC - {"anonymous"}
BUSINESS = frozenset({"admin", "teacher_a", "teacher_b", "student_a", "student_b"})
STAFF = frozenset({"admin", "teacher_a", "teacher_b"})
ADMIN = frozenset({"admin"})
STUDENT = frozenset({"student_a", "student_b"})


@dataclass(frozen=True)
class RouteCase:
    method: str
    template: str
    access: frozenset[str]
    terminal: bool = False


# This table is intentionally exhaustive.  Tests compare it to the generated OpenAPI
# operation set before making requests, so adding or deleting a route cannot silently
# bypass the authorization matrix.
ROUTE_CASES: tuple[RouteCase, ...] = (
    RouteCase("GET", "/health", PUBLIC),
    RouteCase("GET", "/auth/schools", PUBLIC),
    RouteCase("GET", "/auth/captcha", PUBLIC),
    RouteCase("POST", "/auth/login/student", PUBLIC),
    RouteCase("POST", "/auth/login/teacher", PUBLIC),
    RouteCase("POST", "/auth/email/send-code", ANY_AUTH),
    RouteCase("POST", "/auth/email/verify", ANY_AUTH),
    RouteCase("POST", "/auth/logout", ANY_AUTH, terminal=True),
    RouteCase("GET", "/me", ANY_AUTH),
    RouteCase("PUT", "/me", BUSINESS),
    RouteCase("GET", "/me/sessions", ANY_AUTH),
    RouteCase("DELETE", "/me/sessions", ANY_AUTH),
    RouteCase("DELETE", "/me/sessions/{session_id}", ANY_AUTH),
    RouteCase("GET", "/me/assignments", STUDENT),
    RouteCase("GET", "/classes/summary", STAFF),
    RouteCase("GET", "/assignments/summary", STAFF),
    RouteCase("GET", "/assignments/{assignment_id}/roster", STAFF),
    RouteCase("GET", "/assignments/{assignment_id}/archive", BUSINESS),
    RouteCase("GET", "/admin/archives", ADMIN),
    RouteCase("GET", "/admin/archives/eligible", ADMIN),
    RouteCase("POST", "/admin/assignments/{assignment_id}/archive", ADMIN),
    RouteCase("POST", "/archives/{archive_id}/download-token", STAFF),
    RouteCase("GET", "/archive-downloads/{token}", PUBLIC),
    RouteCase("HEAD", "/archive-downloads/{token}", PUBLIC),
    RouteCase("POST", "/admin/archives/{archive_id}/retry", ADMIN),
    RouteCase("DELETE", "/admin/archives/{archive_id}", ADMIN),
    RouteCase("GET", "/users", ADMIN),
    RouteCase("POST", "/users", ADMIN),
    RouteCase("PUT", "/users/{user_id}", ADMIN),
    RouteCase("DELETE", "/users/{user_id}", ADMIN),
    RouteCase("POST", "/users/{user_id}/reset-password", ADMIN),
    RouteCase("POST", "/users/batch", ADMIN),
    RouteCase("GET", "/classes", STAFF),
    RouteCase("POST", "/classes", STAFF),
    RouteCase("PUT", "/classes/{class_id}", STAFF),
    RouteCase("DELETE", "/classes/{class_id}", STAFF),
    RouteCase("GET", "/classes/{class_id}/students", STAFF),
    RouteCase("GET", "/students", STAFF),
    RouteCase("POST", "/classes/{class_id}/students", STAFF),
    RouteCase("PUT", "/students/{student_id}", STAFF),
    RouteCase("DELETE", "/students/{student_id}", STAFF),
    RouteCase("POST", "/students/{student_id}/reset-password", STAFF),
    RouteCase("POST", "/classes/{class_id}/students/batch", STAFF),
    RouteCase("GET", "/courses", BUSINESS),
    RouteCase("POST", "/courses", STAFF),
    RouteCase("PUT", "/courses/{course_id}", STAFF),
    RouteCase("DELETE", "/courses/{course_id}", STAFF),
    RouteCase("GET", "/assignments", BUSINESS),
    RouteCase("POST", "/assignments", STAFF),
    RouteCase("PUT", "/assignments/{assignment_id}", STAFF),
    RouteCase("DELETE", "/assignments/{assignment_id}", STAFF),
    RouteCase("GET", "/submissions", BUSINESS),
    RouteCase("POST", "/assignments/{assignment_id}/submissions", STUDENT),
    RouteCase("GET", "/submissions/{submission_id}/file", BUSINESS),
    RouteCase("POST", "/submissions/{submission_id}/file/download-token", BUSINESS),
    RouteCase("GET", "/submission-downloads/{token}", PUBLIC),
    RouteCase("HEAD", "/submission-downloads/{token}", PUBLIC),
    RouteCase("GET", "/courses/{course_id}/submissions/export", STAFF),
    RouteCase("GET", "/assignments/{assignment_id}/submissions/export", STAFF),
    RouteCase("POST", "/submissions/resumable", STUDENT),
    RouteCase("GET", "/submissions/resumable/{upload_id}", STUDENT),
    RouteCase("POST", "/submissions/resumable/{upload_id}/verify", STUDENT),
    RouteCase(
        "PUT",
        "/submissions/resumable/{upload_id}/files/{file_id}/chunks/{chunk_index}",
        STUDENT,
    ),
    RouteCase("POST", "/submissions/resumable/{upload_id}/complete", STUDENT),
    RouteCase("DELETE", "/submissions/resumable/{upload_id}", STUDENT),
    RouteCase("POST", "/export-jobs", STAFF),
    RouteCase("GET", "/export-jobs", STAFF),
    RouteCase("GET", "/export-jobs/{job_id}", STAFF),
    RouteCase("POST", "/export-jobs/{job_id}/cancel", STAFF),
    RouteCase("POST", "/export-jobs/{job_id}/retry", STAFF),
    RouteCase("POST", "/export-jobs/{job_id}/download-token", STAFF),
    RouteCase("GET", "/export-jobs/downloads/{token}", PUBLIC),
    RouteCase("GET", "/internal/observability", ADMIN),
)


async def _discard_email(_recipient: str | None, _body: str) -> None:
    return None


def _mail_service() -> EmailService:
    return EmailService(sender=_discard_email, timeout_seconds=0.1, max_retries=0)


@dataclass
class MatrixEnvironment:
    client: TestClient
    app: Any
    repo: Repository
    engine: Engine
    storage: FakeStorageService
    ids: dict[str, str]
    schools: dict[str, str]
    tokens: dict[str, str]


@pytest.fixture()
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[MatrixEnvironment]:
    monkeypatch.setenv("TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TELEMETRY_EXPOSE_ENDPOINT", "true")
    monkeypatch.setenv("TELEMETRY_LOOP_INTERVAL_SECONDS", "0.05")
    monkeypatch.setenv("TELEMETRY_RESOURCE_CACHE_SECONDS", "0.1")
    monkeypatch.setenv("TELEMETRY_LOG_REQUESTS", "true")

    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'matrix.db'}")
    create_all(engine)
    factory = create_session_factory(engine)
    seed = factory()
    repo = Repository(seed)
    password_hash = hash_password(PASSWORD)
    ids: dict[str, str] = {}
    schools: dict[str, str] = {}
    with repo.transaction():
        admin = repo.create_user(
            role="admin",
            account="admin",
            name="合成管理员",
            email="admin@example.invalid",
            password=password_hash,
        )
        teacher_a = repo.create_user(
            role="teacher",
            account="teacher-a",
            name="合成教师甲",
            email="teacher-a@example.invalid",
            password=password_hash,
        )
        teacher_b = repo.create_user(
            role="teacher",
            account="teacher-b",
            name="合成教师乙",
            email="teacher-b@example.invalid",
            password=password_hash,
        )
        class_a = repo.create_class(
            school="合成大学甲", grade="2026", major="软件工程", teacher_id=teacher_a.id
        )
        class_b = repo.create_class(
            school="合成大学乙", grade="2026", major="计算机", teacher_id=teacher_b.id
        )
        course_a = repo.create_course(
            semester="2026 秋", name="课程甲", class_id=class_a.id, teacher_id=teacher_a.id
        )
        course_b = repo.create_course(
            semester="2026 秋", name="课程乙", class_id=class_b.id, teacher_id=teacher_b.id
        )
        assignment_a = repo.create_assignment(
            title="作业甲",
            course_id=course_a.id,
            allowed_extensions=[".pdf"],
            max_file_size_mb=5,
            deadline=NOW.replace(tzinfo=None) + timedelta(days=30),
        )
        assignment_b = repo.create_assignment(
            title="作业乙",
            course_id=course_b.id,
            allowed_extensions=[".pdf"],
            max_file_size_mb=5,
            deadline=NOW.replace(tzinfo=None) + timedelta(days=30),
        )
        student_a = repo.create_user(
            role="student",
            account="SA001",
            name="合成学生甲",
            email="student-a@example.invalid",
            password=password_hash,
            student_id="SA001",
            class_id=class_a.id,
        )
        student_a.email_verified = True
        student_b = repo.create_user(
            role="student",
            account="SB001",
            name="合成学生乙",
            email="student-b@example.invalid",
            password=password_hash,
            student_id="SB001",
            class_id=class_b.id,
        )
        student_b.email_verified = True
        unverified = repo.create_user(
            role="student",
            account="SU001",
            name="未验证学生",
            email="student-u@example.invalid",
            password=password_hash,
            student_id="SU001",
            class_id=class_a.id,
        )
        submission_a = repo.create_submission(
            student_id=student_a.id,
            assignment_id=assignment_a.id,
            files=[
                {
                    "name": "own.pdf",
                    "size": 3,
                    "type": ".pdf",
                    "storageId": "own.pdf",
                }
            ],
            comment="合成提交",
            submitted_at=NOW.replace(tzinfo=None),
        )
        submission_b = repo.create_submission(
            student_id=student_b.id,
            assignment_id=assignment_b.id,
            files=[
                {
                    "name": "other.pdf",
                    "size": 5,
                    "type": ".pdf",
                    "storageId": "other.pdf",
                }
            ],
            comment="其他合成提交",
            submitted_at=NOW.replace(tzinfo=None),
        )
        ids.update(
            {
                "admin": admin.id,
                "teacher_a": teacher_a.id,
                "teacher_b": teacher_b.id,
                "class_a": class_a.id,
                "class_b": class_b.id,
                "course_a": course_a.id,
                "course_b": course_b.id,
                "assignment_a": assignment_a.id,
                "assignment_b": assignment_b.id,
                "student_a": student_a.id,
                "student_b": student_b.id,
                "unverified": unverified.id,
                "submission_a": submission_a.id,
                "submission_b": submission_b.id,
            }
        )
        schools.update(
            {
                "student_a": class_a.school,
                "student_b": class_b.school,
                "unverified": class_a.school,
            }
        )

    tokens: dict[str, str] = {}
    for actor, account in (
        ("admin", "admin"),
        ("teacher_a", "teacher-a"),
        ("teacher_b", "teacher-b"),
    ):
        result = AuthService(repo).login(account, PASSWORD, NOW)
        assert result.ok and result.token is not None
        tokens[actor] = result.token
    for actor, student_id in (
        ("student_a", "SA001"),
        ("student_b", "SB001"),
        ("unverified", "SU001"),
    ):
        result = AuthService(repo).login_student(
            schools[actor], student_id, PASSWORD, NOW
        )
        assert result.ok and result.token is not None
        tokens[actor] = result.token

    storage = FakeStorageService()
    storage.objects["own.pdf"] = b"own"
    storage.objects["other.pdf"] = b"other"
    app = create_app()

    def repository_dependency():
        session = factory()
        try:
            yield Repository(session)
        finally:
            session.close()

    app.dependency_overrides[get_repository] = repository_dependency
    app.dependency_overrides[get_storage_service] = lambda: storage
    app.dependency_overrides[get_email_service] = _mail_service
    app.dependency_overrides[now_provider] = lambda: NOW
    with TestClient(app) as client:
        yield MatrixEnvironment(
            client=client,
            app=app,
            repo=repo,
            engine=engine,
            storage=storage,
            ids=ids,
            schools=schools,
            tokens=tokens,
        )
    seed.close()
    engine.dispose()


def _headers(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


def _path(template: str) -> str:
    path = template
    for placeholder in re.findall(r"\{[^}]+\}", template):
        replacement = "0" if placeholder == "{chunk_index}" else "missing-id"
        path = path.replace(placeholder, replacement)
    if template == "/export-jobs/downloads/{token}":
        path = "/export-jobs/downloads/invalid-token"
    if template == "/submission-downloads/{token}":
        path = "/submission-downloads/invalid-token"
    if template == "/archive-downloads/{token}":
        path = "/archive-downloads/invalid-token"
    if template == "/submissions/{submission_id}/file":
        path += "?storageId=missing"
    return path


def _body(template: str) -> dict[str, Any] | None:
    if template == "/me":
        return {}
    if template.startswith("/auth/login/"):
        return {}
    if template == "/auth/email/send-code":
        return {"email": "not-an-email"}
    if template == "/auth/email/verify":
        return {"code": "000000", "newPassword": "x"}
    if template == "/users/batch":
        return {"records": []}
    if template == "/classes/{class_id}/students/batch":
        return {"records": []}
    if template in {
        "/users",
        "/classes",
        "/courses",
        "/assignments",
        "/export-jobs",
        "/submissions/resumable",
    }:
        return {}
    if template == "/submissions/resumable/{upload_id}/complete":
        return {"comment": ""}
    if template == "/submissions/{submission_id}/file/download-token":
        return {"storageId": "missing"}
    if template.endswith("/reset-password"):
        return {"newPassword": "new-password"}
    return None


def _call(
    environment: MatrixEnvironment,
    case: RouteCase,
    *,
    token: str | None,
) -> Any:
    kwargs: dict[str, Any] = {"headers": _headers(token)}
    body = _body(case.template)
    if body is not None:
        kwargs["json"] = body
    if case.template.endswith("/chunks/{chunk_index}"):
        kwargs["content"] = b"x"
    return environment.client.request(case.method, _path(case.template), **kwargs)


def test_route_matrix_table_covers_every_openapi_operation(environment: MatrixEnvironment) -> None:
    actual = {
        (method.upper(), template)
        for template, operations in environment.app.openapi()["paths"].items()
        for method in operations
    }
    expected = {(case.method.upper(), case.template) for case in ROUTE_CASES}
    assert actual == expected


@pytest.mark.parametrize(
    "actor",
    ["anonymous", "admin", "teacher_a", "teacher_b", "student_a", "student_b", "unverified"],
)
def test_every_route_enforces_expected_actor_matrix(
    environment: MatrixEnvironment, actor: str
) -> None:
    token = environment.tokens.get(actor)
    ordered = [case for case in ROUTE_CASES if not case.terminal] + [
        case for case in ROUTE_CASES if case.terminal
    ]
    failures: list[str] = []
    for case in ordered:
        response = _call(environment, case, token=token)
        allowed = actor in case.access
        if allowed:
            if response.status_code in {401, 403} or response.status_code >= 500:
                failures.append(
                    f"{case.method} {case.template}: allowed actor got {response.status_code}"
                )
        else:
            expected = 401 if actor == "anonymous" else 403
            if response.status_code != expected:
                failures.append(
                    f"{case.method} {case.template}: expected {expected}, "
                    f"got {response.status_code} for {actor}"
                )
    assert not failures, "\n".join(failures)


def test_role_change_invalidates_old_token_across_all_protected_routes(
    environment: MatrixEnvironment,
) -> None:
    token = environment.tokens["teacher_a"]
    teacher = environment.repo.get_user(environment.ids["teacher_a"])
    assert teacher is not None
    with environment.repo.transaction():
        teacher.role = "admin"

    protected = [case for case in ROUTE_CASES if case.access is not PUBLIC]
    for case in protected:
        response = _call(environment, case, token=token)
        assert response.status_code == 401, (
            f"{case.method} {case.template} accepted a token after role change: "
            f"{response.status_code}"
        )


def test_teacher_and_student_object_scope_cannot_cross_tenants(
    environment: MatrixEnvironment,
) -> None:
    teacher = _headers(environment.tokens["teacher_a"])
    student = _headers(environment.tokens["student_a"])
    ids = environment.ids

    denied_responses = [
        environment.client.get(f"/classes/{ids['class_b']}/students", headers=teacher),
        environment.client.put(
            f"/classes/{ids['class_b']}",
            headers=teacher,
            json={"school": "越权", "grade": "2026", "major": "越权"},
        ),
        environment.client.get(
            f"/courses/{ids['course_b']}/submissions/export", headers=teacher
        ),
        environment.client.get(
            f"/assignments/{ids['assignment_b']}/roster", headers=teacher
        ),
        environment.client.get(
            f"/assignments/{ids['assignment_b']}/submissions/export", headers=teacher
        ),
        environment.client.get(
            f"/submissions/{ids['submission_b']}/file?storageId=other.pdf",
            headers=student,
        ),
        environment.client.post(
            f"/assignments/{ids['assignment_b']}/submissions",
            headers=student,
            files={"files": ("cross.pdf", b"cross", "application/pdf")},
        ),
        environment.client.post(
            "/export-jobs",
            headers=teacher,
            json={
                "scopeType": "course",
                "scopeId": ids["course_b"],
                "exportType": "status",
            },
        ),
    ]
    assert [response.status_code for response in denied_responses] == [403] * len(
        denied_responses
    )

    assert [row["id"] for row in environment.client.get(
        "/courses", headers=teacher
    ).json()] == [ids["course_a"]]
    assert [row["id"] for row in environment.client.get(
        "/assignments", headers=teacher
    ).json()] == [ids["assignment_a"]]
    assert {row["id"] for row in environment.client.get(
        "/submissions", headers=student
    ).json()} == {ids["submission_a"]}


def test_request_id_is_propagated_and_logs_are_redacted(
    environment: MatrixEnvironment, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="app.telemetry")
    response = environment.client.get(
        "/me/assignments?studentId=SA001&token=top-secret",
        headers={
            "Authorization": "Bearer sensitive-token-value",
            "X-Request-ID": "client-request-123",
        },
    )
    assert response.status_code == 401
    assert response.headers["x-request-id"] == "client-request-123"
    cors = environment.client.get(
        "/health", headers={"Origin": "http://localhost:5173"}
    )
    assert "X-Request-ID" in cors.headers["access-control-expose-headers"]

    invalid = environment.client.get(
        "/health", headers={"X-Request-ID": "contains spaces and / path"}
    )
    assert invalid.status_code == 200
    generated = invalid.headers["x-request-id"]
    assert generated != "contains spaces and / path"
    assert REQUEST_ID_RE.fullmatch(generated)

    payloads = [json.loads(record.getMessage()) for record in caplog.records]
    requests = [item for item in payloads if item.get("event") == "http_request"]
    assert requests
    joined = "\n".join(json.dumps(item, ensure_ascii=False) for item in requests)
    for forbidden in (
        "SA001",
        "top-secret",
        "sensitive-token-value",
        "studentId",
        "token=",
        "?",
    ):
        assert forbidden not in joined
    assert any(item["requestId"] == "client-request-123" for item in requests)
    assert any(item["route"] == "/me/assignments" for item in requests)


def test_admin_snapshot_has_errors_latency_event_loop_and_resources(
    environment: MatrixEnvironment,
) -> None:
    environment.client.get("/classes?credential=must-not-appear")
    admin = _headers(environment.tokens["admin"])
    invalid = environment.client.post("/classes", headers=admin, json={})
    assert invalid.status_code == 422
    assert environment.client.get("/route-that-does-not-exist").status_code == 404

    teacher = _headers(environment.tokens["teacher_a"])
    student = _headers(environment.tokens["student_a"])
    unverified = _headers(environment.tokens["unverified"])
    assert environment.client.get("/internal/observability", headers=teacher).status_code == 403
    assert environment.client.get("/internal/observability", headers=student).status_code == 403
    assert environment.client.get("/internal/observability", headers=unverified).status_code == 403
    assert environment.client.get("/internal/observability").status_code == 401

    # Give the in-process lag sampler time to record at least one heartbeat.
    time.sleep(0.12)
    snapshot = environment.client.get("/internal/observability", headers=admin)
    assert snapshot.status_code == 200, snapshot.text
    body = snapshot.json()
    assert body["status"] == "ok"
    assert body["requests"]["total"] >= 6
    assert body["requests"]["errorCodes"]["UNAUTHENTICATED"] >= 1
    assert body["requests"]["errorCodes"]["REQUEST_VALIDATION_ERROR"] >= 1
    assert body["requests"]["errorCodes"]["NOT_FOUND"] >= 1
    assert body["latencyMs"]["sampleCount"] >= 6
    assert body["latencyMs"]["p50"] is not None
    assert body["eventLoop"]["sampleCount"] >= 1
    assert body["eventLoop"]["lagMs"]["max"] is not None
    assert body["resources"]["processRssBytes"] > 0
    assert body["resources"]["threadCount"] >= 1
    assert body["resources"]["tempDiskTotalBytes"] > 0
    assert "credential" not in snapshot.text
    assert "SA001" not in snapshot.text
    assert "teacher-a" not in snapshot.text


@pytest.mark.asyncio
async def test_event_loop_sampler_detects_a_blocked_loop() -> None:
    state = TelemetryState(loop_interval_seconds=0.02, resource_cache_seconds=0.01)
    sampler = _EventLoopLagSampler(state)
    await sampler.start()
    try:
        await asyncio.sleep(0.03)
        time.sleep(0.08)
        await asyncio.sleep(0.05)
    finally:
        await sampler.stop()
    assert state.loop_lag_ms
    assert max(state.loop_lag_ms) >= 40
