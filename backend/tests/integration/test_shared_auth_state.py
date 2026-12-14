"""多实例验证码、限流、会话撤销与当前客户端轮换的专用自动化测试。"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import re
import pytest
from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy import event, select
from sqlalchemy.engine import Engine

from app.adapters.email_service import EmailService
from app.api.deps import get_email_service, get_repository, now_provider
from app.db import create_all, create_db_engine, create_session_factory
from app.main import create_app
from app.repository import Repository
from app.services.auth_service import ALGORITHM, AuthService
from app.services.captcha_service import CaptchaService
from app.services.email_verification_service import (
    EMAIL_PURPOSE_CHANGE,
    EMAIL_PURPOSE_VERIFY,
    MAX_ATTEMPTS,
    EmailVerificationService,
)
from app.services.password_service import hash_password, verify_password
from app.services.shared_auth_state import (
    AUTH_CODE_KIND_EMAIL,
    RateLimitExceeded,
    SharedAuthState,
    metadata,
)

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
SECRET = "shared-auth-test-secret-key-0123456789abcdef"
PASSWORD = "pw123456"


class MailCapture:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    async def send(self, recipient: str, body: str) -> None:
        self.messages.append((recipient, body))

    def service(self) -> EmailService:
        return EmailService(sender=self.send, max_retries=0, timeout_seconds=1)

    def latest_code(self) -> str:
        match = re.search(r"验证码为：(\d{6})", self.messages[-1][1])
        assert match is not None
        return match.group(1)


def _seed_student(repo: Repository, *, verified: bool = True) -> tuple[str, str, str]:
    with repo.transaction():
        teacher = repo.create_user(
            role="teacher",
            account="teacher",
            name="教师",
            email="teacher@example.com",
            password=hash_password(PASSWORD),
        )
        clazz = repo.create_class(
            school="测试大学", grade="2026", major="软件工程", teacher_id=teacher.id
        )
        student = repo.create_user(
            role="student",
            account="S001",
            name="学生",
            email="student@example.com",
            password=hash_password(PASSWORD),
            student_id="S001",
            class_id=clazz.id,
        )
        student.email_verified = verified
    return student.id, clazz.id, teacher.id


def _seed_teacher(repo: Repository) -> str:
    with repo.transaction():
        teacher = repo.create_user(
            role="teacher",
            account="teacher",
            name="教师",
            email="teacher@example.com",
            password=hash_password(PASSWORD),
        )
    return teacher.id


def _file_engine(path) -> Engine:
    return create_db_engine(f"sqlite+pysqlite:///{path}")


def test_email_code_issued_on_one_instance_consumes_on_another(tmp_path) -> None:
    db_path = tmp_path / "shared.db"
    engine_a = _file_engine(db_path)
    engine_b = _file_engine(db_path)
    create_all(engine_a)
    session_a = create_session_factory(engine_a)()
    session_b = create_session_factory(engine_b)()
    try:
        repo_a = Repository(session_a)
        user_id = _seed_teacher(repo_a)
        service_a = EmailVerificationService(
            SharedAuthState(session_a, secret_key=SECRET)
        )
        service_b = EmailVerificationService(
            SharedAuthState(session_b, secret_key=SECRET)
        )
        code = service_a.generate(
            user_id,
            now=1_000.0,
            email="teacher@example.com",
            purpose=EMAIL_PURPOSE_CHANGE,
        )
        stored = session_a.execute(
            select(
                metadata.tables["ext_auth_codes"].c.secret_hash,
                metadata.tables["ext_auth_codes"].c.email,
            )
        ).one()
        assert stored.secret_hash != code
        assert code not in stored.secret_hash
        assert stored.email == "teacher@example.com"

        result = service_b.consume_result(
            user_id,
            code,
            now=1_001.0,
            email="teacher@example.com",
            purpose=EMAIL_PURPOSE_CHANGE,
        )
        assert result.ok is True
        assert result.purpose == EMAIL_PURPOSE_CHANGE
        assert service_a.consume(
            user_id,
            code,
            now=1_002.0,
            email="teacher@example.com",
            purpose=EMAIL_PURPOSE_CHANGE,
        ) is None
    finally:
        session_a.close()
        session_b.close()
        engine_a.dispose()
        engine_b.dispose()


def test_captcha_issued_on_one_instance_verifies_on_another(tmp_path) -> None:
    db_path = tmp_path / "captcha.db"
    engine_a = _file_engine(db_path)
    engine_b = _file_engine(db_path)
    create_all(engine_a)
    session_a = create_session_factory(engine_a)()
    session_b = create_session_factory(engine_b)()
    try:
        service_a = CaptchaService(SharedAuthState(session_a, secret_key=SECRET))
        service_b = CaptchaService(SharedAuthState(session_b, secret_key=SECRET))
        captcha_id, image = service_a.generate(900.0, identity="instance-a")
        encoded = image.split(",", 1)[1]
        svg = base64.b64decode(encoded).decode("utf-8")
        answer = "".join(re.findall(r">([A-Z2-9])</text>", svg))
        assert len(answer) == 4
        assert service_b.verify(captcha_id, answer.lower(), now=901.0) is True
        assert service_b.verify(captcha_id, answer, now=902.0) is False
    finally:
        session_a.close()
        session_b.close()
        engine_a.dispose()
        engine_b.dispose()


def test_concurrent_code_reuse_has_exactly_one_winner(tmp_path) -> None:
    db_path = tmp_path / "concurrent.db"
    engine_a = _file_engine(db_path)
    engine_b = _file_engine(db_path)
    create_all(engine_a)
    setup = create_session_factory(engine_a)()
    try:
        user_id = _seed_teacher(Repository(setup))
        issuer = EmailVerificationService(
            SharedAuthState(setup, secret_key=SECRET)
        )
        code = issuer.generate(user_id, now=2_000.0, email="teacher@example.com")
    finally:
        setup.close()

    def consume(engine: Engine) -> bool:
        with create_session_factory(engine)() as session:
            service = EmailVerificationService(
                SharedAuthState(session, secret_key=SECRET)
            )
            return service.consume(
                user_id,
                code,
                now=2_001.0,
                email="teacher@example.com",
                purpose=EMAIL_PURPOSE_VERIFY,
            ) is not None

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(consume, (engine_a, engine_b)))
        assert sorted(results) == [False, True]
    finally:
        engine_a.dispose()
        engine_b.dispose()


def test_send_cooldown_is_shared_and_expires(tmp_path) -> None:
    db_path = tmp_path / "cooldown.db"
    engine_a = _file_engine(db_path)
    engine_b = _file_engine(db_path)
    create_all(engine_a)
    session_a = create_session_factory(engine_a)()
    session_b = create_session_factory(engine_b)()
    try:
        service_a = EmailVerificationService(SharedAuthState(session_a, secret_key=SECRET))
        service_b = EmailVerificationService(SharedAuthState(session_b, secret_key=SECRET))
        first = service_a.generate(
            "user-1",
            now=3_000.0,
            email="one@example.com",
            enforce_limits=True,
        )
        with pytest.raises(RateLimitExceeded) as denied:
            service_b.generate(
                "user-1",
                now=3_010.0,
                email="one@example.com",
                enforce_limits=True,
            )
        assert denied.value.retry_after_seconds == 50
        second = service_b.generate(
            "user-1",
            now=3_061.0,
            email="one@example.com",
            enforce_limits=True,
        )
        assert first != second
    finally:
        session_a.close()
        session_b.close()
        engine_a.dispose()
        engine_b.dispose()


def test_expired_and_attempt_limited_codes_fail_closed(tmp_path) -> None:
    engine = _file_engine(tmp_path / "expiry.db")
    create_all(engine)
    session = create_session_factory(engine)()
    try:
        service = EmailVerificationService(SharedAuthState(session, secret_key=SECRET))
        expired = service.generate("expired", now=4_000.0, email="a@example.com")
        assert service.consume(
            "expired", expired, now=4_601.0, email="a@example.com"
        ) is None
        valid = service.generate("limited", now=5_000.0, email="a@example.com")
        wrong = "000000" if valid != "000000" else "111111"
        for index in range(MAX_ATTEMPTS):
            assert service.consume(
                "limited", wrong, now=5_001.0 + index, email="a@example.com"
            ) is None
        result = service.consume_result(
            "limited", valid, now=5_010.0, email="a@example.com"
        )
        assert result.ok is False
        assert result.reason == "used"
        assert result.attempts_remaining == 0
    finally:
        session.close()
        engine.dispose()


def test_session_revoked_from_second_instance_immediately_rejected(tmp_path) -> None:
    db_path = tmp_path / "sessions.db"
    engine_a = _file_engine(db_path)
    engine_b = _file_engine(db_path)
    create_all(engine_a)
    session_a = create_session_factory(engine_a)()
    session_b = create_session_factory(engine_b)()
    try:
        repo_a = Repository(session_a)
        user_id = _seed_teacher(repo_a)
        auth_a = AuthService(repo_a, secret_key=SECRET)
        auth_b = AuthService(Repository(session_b), secret_key=SECRET)
        login = auth_a.login("teacher", PASSWORD, NOW)
        assert login.ok and login.token
        verified = auth_b.verify_token(login.token, NOW)
        assert verified.ok and verified.session_id
        context = auth_b.authenticate_token(verified, NOW)
        assert context is not None and context.user.id == user_id

        assert auth_b.revoke_session(
            user_id=user_id, session_id=verified.session_id, now=NOW
        ) is True
        assert auth_a.authenticate_token(auth_a.verify_token(login.token, NOW), NOW) is None
    finally:
        session_a.close()
        session_b.close()
        engine_a.dispose()
        engine_b.dispose()


@pytest.fixture()
def api_client(tmp_path) -> Iterator[tuple[TestClient, Repository, MailCapture, Engine]]:
    engine = _file_engine(tmp_path / "api.db")
    create_all(engine)
    factory = create_session_factory(engine)
    repo = Repository(factory())
    _seed_student(repo)
    mail = MailCapture()
    app = create_app()
    app.dependency_overrides[get_repository] = lambda: Repository(factory())
    app.dependency_overrides[get_email_service] = mail.service
    app.dependency_overrides[now_provider] = lambda: NOW
    with TestClient(app) as client:
        yield client, repo, mail, engine
    repo.session.close()
    engine.dispose()


def test_student_login_uses_cross_instance_captcha_contract(api_client) -> None:
    client, _repo, _mail, _engine = api_client
    captcha = client.get("/auth/captcha")
    assert captcha.status_code == 200, captcha.text
    image = captcha.json()["image"]
    svg = base64.b64decode(image.split(",", 1)[1]).decode("utf-8")
    answer = "".join(re.findall(r">([A-Z2-9])</text>", svg))
    response = client.post(
        "/auth/login/student",
        json={
            "school": "测试大学",
            "studentId": "S001",
            "password": PASSWORD,
            "captchaId": captcha.json()["captchaId"],
            "captcha": answer,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["access_token"]


def test_login_request_rate_limit_returns_retry_metadata(api_client) -> None:
    client, _repo, _mail, _engine = api_client
    statuses: list[int] = []
    for _ in range(13):
        response = client.post(
            "/auth/login/teacher",
            json={"account": "teacher", "password": "wrong-password"},
        )
        statuses.append(response.status_code)
    assert statuses[:12] == [401] * 12
    assert statuses[12] == 429
    assert response.json()["detail"]["error_code"] == "RATE_LIMITED"
    assert response.json()["detail"]["details"]["retry_after_seconds"] > 0
    assert int(response.headers["Retry-After"]) > 0


def test_legacy_jwt_is_rejected_by_default_and_opt_in_is_explicit(tmp_path, monkeypatch) -> None:
    engine = _file_engine(tmp_path / "legacy.db")
    create_all(engine)
    session = create_session_factory(engine)()
    try:
        repo = Repository(session)
        user_id = _seed_teacher(repo)
        legacy = jwt.encode(
            {
                "sub": user_id,
                "acct": "teacher",
                "role": "teacher",
                "iat": int(NOW.timestamp()),
                "exp": int((NOW + timedelta(minutes=20)).timestamp()),
            },
            SECRET,
            algorithm=ALGORITHM,
        )
        auth = AuthService(repo, secret_key=SECRET)
        monkeypatch.delenv("AUTH_LEGACY_JWT_COMPAT", raising=False)
        assert auth.verify_token(legacy, NOW).ok is False
        monkeypatch.setenv("AUTH_LEGACY_JWT_COMPAT", "true")
        parsed = auth.verify_token(legacy, NOW)
        assert parsed.ok is True and parsed.legacy_compat is True
        assert auth.authenticate_token(parsed, NOW) is not None
    finally:
        session.close()
        engine.dispose()


def test_api_logout_revokes_current_session(api_client) -> None:
    client, repo, _mail, _engine = api_client
    login = client.post(
        "/auth/login/teacher", json={"account": "teacher", "password": PASSWORD}
    )
    assert login.status_code == 200, login.text
    token = login.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/me", headers=headers).status_code == 200
    logout = client.post("/auth/logout", headers=headers)
    assert logout.status_code == 200, logout.text
    assert logout.json()["revoked"] is True
    assert client.get("/me", headers=headers).status_code == 401


def test_password_change_rotates_current_token_and_revokes_old(api_client) -> None:
    client, _repo, mail, _engine = api_client
    login = client.post(
        "/auth/login/teacher", json={"account": "teacher", "password": PASSWORD}
    )
    assert login.status_code == 200
    old_token = login.json()["access_token"]
    old_headers = {"Authorization": f"Bearer {old_token}"}

    sent = client.post("/auth/email/send-code", headers=old_headers, json={})
    assert sent.status_code == 200, sent.text
    verified = client.post(
        "/auth/email/verify",
        headers=old_headers,
        json={"code": mail.latest_code(), "newPassword": "new-password-789"},
    )
    assert verified.status_code == 200, verified.text
    body = verified.json()
    assert body["access_token"]
    assert body["access_token"] != old_token
    assert client.get("/me", headers=old_headers).status_code == 401

    new_headers = {"Authorization": f"Bearer {body['access_token']}"}
    assert client.get("/me", headers=new_headers).status_code == 200
    with create_session_factory(_engine)() as session:
        assert AuthService(Repository(session)).login(
            "teacher", "new-password-789", NOW
        ).ok


def test_unverified_user_can_list_sessions_but_not_business_data(api_client) -> None:
    client, repo, _mail, _engine = api_client
    student = repo.get_student_by_school_and_id("测试大学", "S001")
    assert student is not None
    with repo.transaction():
        student.email_verified = False
    login = client.post(
        "/auth/login/student",
        json={
            "school": "测试大学",
            "studentId": "S001",
            "password": PASSWORD,
            "captchaId": "unused",
            "captcha": "unused",
        },
    )
    # 图形验证码未通过时不会签发令牌；这里直接使用服务层令牌验证受限用户门控。
    assert login.status_code == 400
    token = AuthService(repo).login_student("测试大学", "S001", PASSWORD, NOW).token
    assert token
    headers = {"Authorization": f"Bearer {token}"}
    sessions = client.get("/me/sessions", headers=headers)
    assert sessions.status_code == 200, sessions.text
    assert sessions.json()["currentSessionId"]
    assert client.get("/courses", headers=headers).status_code == 403


def test_current_user_session_check_adds_no_extra_select(api_client) -> None:
    client, repo, _mail, engine = api_client
    login = AuthService(repo).login("teacher", PASSWORD, NOW)
    assert login.ok and login.token
    headers = {"Authorization": f"Bearer {login.token}"}
    statements: list[str] = []

    def record(_conn, _cursor, statement, _params, _context, _many) -> None:
        if (
            statement.lstrip().upper().startswith("SELECT")
            and "sqlite_master" not in statement
        ):
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        response = client.get("/me", headers=headers)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert response.status_code == 200
    # 认证联合查询 + /me 自身的用户读取；会话校验没有额外业务 SELECT。
    # sqlite_master 反射由 Repository 构造负责，不计入本次会话查询断言。
    assert len(statements) == 2
