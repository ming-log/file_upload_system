"""D 组 P0 安全与数据范围回归测试（全程隔离、无真实外部连接）。"""

from __future__ import annotations

import base64
import re
from collections.abc import Iterator
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from app.adapters.email_service import EmailService
from app.adapters.storage_service import FakeStorageService
from app.api.deps import (
    get_email_service,
    get_email_verification_service,
    get_repository,
    get_storage_service,
    now_provider,
)
from app.create_admin import create_initial_admin
from app.db import Base, create_db_engine, create_session_factory
from app.main import create_app
from app.migrate_passwords import migrate_passwords
from app.repository import Repository
from app.services.auth_service import AuthService, validate_secret_key_configuration
from app.services.email_verification_service import (
    EMAIL_PURPOSE_CHANGE,
    EmailVerificationService,
)
from app.services.password_service import hash_password, is_argon2id_hash, verify_password

NOW = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
PASSWORD = "pw123456"


async def _noop_sleep(_seconds: float) -> None:
    return None


class MailCapture:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []
        self.fail = False

    async def send(self, recipient: str, body: str) -> None:
        if self.fail:
            raise OSError("simulated mail outage")
        self.messages.append((recipient, body))

    def service(self) -> EmailService:
        return EmailService(
            sender=self.send,
            sleep=_noop_sleep,
            timeout_seconds=1,
            max_retries=0,
        )

    def latest_code(self) -> str:
        match = re.search(r"验证码为：(\d{6})", self.messages[-1][1])
        assert match is not None
        return match.group(1)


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
def storage() -> FakeStorageService:
    service = FakeStorageService()
    service.objects["own.pdf"] = b"own"
    service.objects["other.pdf"] = b"other"
    return service


@pytest.fixture()
def mail() -> MailCapture:
    return MailCapture()


@pytest.fixture()
def verification() -> EmailVerificationService:
    return EmailVerificationService()


@pytest.fixture()
def world(repo: Repository) -> dict[str, str]:
    with repo.transaction():
        admin = repo.create_user(
            role="admin",
            account="admin",
            name="管理员",
            email="admin@example.com",
            password=hash_password(PASSWORD),
        )
        teacher_a = repo.create_user(
            role="teacher",
            account="teacher-a",
            name="教师甲",
            email="ta@example.com",
            password=hash_password(PASSWORD),
        )
        teacher_b = repo.create_user(
            role="teacher",
            account="teacher-b",
            name="教师乙",
            email="tb@example.com",
            password=hash_password(PASSWORD),
        )
        class_a = repo.create_class(
            school="清华", grade="2026", major="软件工程", teacher_id=teacher_a.id
        )
        class_b = repo.create_class(
            school="北大", grade="2026", major="计算机", teacher_id=teacher_b.id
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
            deadline=datetime(2029, 1, 1, 10, 0),
        )
        assignment_b = repo.create_assignment(
            title="作业乙",
            course_id=course_b.id,
            allowed_extensions=[".pdf"],
            max_file_size_mb=5,
            deadline=datetime(2029, 1, 1, 10, 0),
        )
        student_a = repo.create_user(
            role="student",
            account="SA",
            name="学生甲",
            email="sa@example.com",
            password=hash_password(PASSWORD),
            student_id="SA",
            class_id=class_a.id,
        )
        student_a.email_verified = True
        student_b = repo.create_user(
            role="student",
            account="SB",
            name="学生乙",
            email="sb@example.com",
            password=hash_password(PASSWORD),
            student_id="SB",
            class_id=class_b.id,
        )
        student_b.email_verified = True
        unverified = repo.create_user(
            role="student",
            account="SU",
            name="待验证学生",
            email="su@example.com",
            password=hash_password(PASSWORD),
            student_id="SU",
            class_id=class_a.id,
        )
        sub_a = repo.create_submission(
            student_id=student_a.id,
            assignment_id=assignment_a.id,
            files=[{"name": "own.pdf", "size": 3, "type": ".pdf", "storageId": "own.pdf"}],
            comment="本人提交",
            submitted_at=datetime(2026, 12, 1, 10, 0),
        )
        repo.create_submission(
            student_id=student_b.id,
            assignment_id=assignment_b.id,
            files=[
                {"name": "other.pdf", "size": 5, "type": ".pdf", "storageId": "other.pdf"}
            ],
            comment="他人提交",
            submitted_at=datetime(2026, 12, 2, 10, 0),
        )
        return {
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
            "sub_a": sub_a.id,
        }


@pytest.fixture()
def client(
    repo: Repository,
    storage: FakeStorageService,
    mail: MailCapture,
    verification: EmailVerificationService,
    world: dict[str, str],
) -> Iterator[TestClient]:
    app = create_app()
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_storage_service] = lambda: storage
    app.dependency_overrides[get_email_service] = mail.service
    app.dependency_overrides[get_email_verification_service] = lambda: verification
    app.dependency_overrides[now_provider] = lambda: NOW
    with TestClient(app) as test_client:
        yield test_client


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def teacher_token(repo: Repository, account: str = "admin") -> str:
    result = AuthService(repo).login(account, PASSWORD, NOW)
    assert result.ok and result.token
    return result.token


def student_token(repo: Repository, student_id: str) -> str:
    school = "清华"
    result = AuthService(repo).login_student(school, student_id, PASSWORD, NOW)
    assert result.ok and result.token
    return result.token


def test_password_never_serialized_and_new_hash_is_argon2id(
    client: TestClient, repo: Repository, world: dict[str, str]
) -> None:
    token = teacher_token(repo)
    users = client.get("/users", headers=auth(token))
    assert users.status_code == 200
    assert "password" not in users.json()[0]
    students = client.get(
        f"/classes/{world['class_a']}/students", headers=auth(token)
    )
    assert students.status_code == 200
    assert all("password" not in row for row in students.json())

    missing = client.post(
        "/users",
        headers=auth(token),
        json={
            "role": "teacher",
            "account": "new-teacher",
            "name": "新教师",
            "email": "new@example.com",
            "password": "",
        },
    )
    assert missing.status_code == 400

    created = client.post(
        "/users",
        headers=auth(token),
        json={
            "role": "teacher",
            "account": "new-teacher",
            "name": "新教师",
            "email": "new@example.com",
            "password": "unique-123",
        },
    )
    assert created.status_code == 200, created.text
    assert "password" not in created.json()
    stored = repo.get_user_by_account("new-teacher")
    assert stored is not None and is_argon2id_hash(stored.password)
    original_hash = stored.password

    preserved = client.put(
        f"/users/{stored.id}",
        headers=auth(token),
        json={
            "role": "teacher",
            "account": "new-teacher",
            "name": "改名教师",
            "email": "new@example.com",
            "password": "",
        },
    )
    assert preserved.status_code == 200, preserved.text
    repo.session.refresh(stored)
    assert stored.password == original_hash
    assert AuthService(repo).login("new-teacher", "unique-123", NOW).ok

    # 教职工账号与学生学号是独立登录命名空间，同值不构成跨命名空间冲突。
    cross_namespace_staff = client.post(
        "/users",
        headers=auth(token),
        json={
            "role": "teacher",
            "account": "SA",
            "name": "同文教师账号",
            "email": "staff-sa@example.com",
            "password": "unique-123",
        },
    )
    assert cross_namespace_staff.status_code == 200, cross_namespace_staff.text
    cross_namespace_student = client.post(
        f"/classes/{world['class_a']}/students",
        headers=auth(token),
        json={
            "studentId": "teacher-b",
            "name": "同文学号",
            "email": "",
            "password": "unique-456",
        },
    )
    assert cross_namespace_student.status_code == 200, cross_namespace_student.text

    # 同一命名空间内的重复仍必须拒绝。
    staff_collision = client.post(
        "/users",
        headers=auth(token),
        json={
            "role": "teacher",
            "account": "new-teacher",
            "name": "重复教师",
            "email": "staff-duplicate@example.com",
            "password": "unique-789",
        },
    )
    assert staff_collision.status_code == 409
    student_collision = client.post(
        f"/classes/{world['class_a']}/students",
        headers=auth(token),
        json={
            "studentId": "SA",
            "name": "重复学生",
            "email": "",
            "password": "unique-789",
        },
    )
    assert student_collision.status_code == 409


def test_same_text_staff_and_student_login_into_their_own_namespace(
    client: TestClient, repo: Repository, world: dict[str, str]
) -> None:
    admin_token = teacher_token(repo)
    shared_text = "SHARED-ID"
    staff_password = "staff-shared-123"
    student_password = "student-shared-123"

    staff = client.post(
        "/users",
        headers=auth(admin_token),
        json={
            "role": "teacher",
            "account": shared_text,
            "name": "同文教师",
            "email": "shared-staff@example.com",
            "password": staff_password,
        },
    )
    assert staff.status_code == 200, staff.text
    student = client.post(
        f"/classes/{world['class_a']}/students",
        headers=auth(admin_token),
        json={
            "studentId": shared_text,
            "name": "同文学生",
            "email": "shared-student@example.com",
            "password": student_password,
        },
    )
    assert student.status_code == 200, student.text
    assert staff.json()["role"] == "teacher"
    assert student.json()["studentId"] == shared_text
    assert staff.json()["id"] != student.json()["id"]

    teacher_login = client.post(
        "/auth/login/teacher",
        json={"account": shared_text, "password": staff_password},
    )
    assert teacher_login.status_code == 200, teacher_login.text
    teacher_body = teacher_login.json()
    assert teacher_body["user"]["id"] == staff.json()["id"]
    assert teacher_body["user"]["role"] == "teacher"

    captcha = client.get("/auth/captcha")
    assert captcha.status_code == 200, captcha.text
    svg = base64.b64decode(captcha.json()["image"].split(",", 1)[1]).decode("utf-8")
    answer = "".join(re.findall(r">([A-Z2-9])</text>", svg))
    student_login = client.post(
        "/auth/login/student",
        json={
            "school": "清华",
            "studentId": shared_text,
            "password": student_password,
            "captchaId": captcha.json()["captchaId"],
            "captcha": answer,
        },
    )
    assert student_login.status_code == 200, student_login.text
    student_body = student_login.json()
    assert student_body["user"]["id"] == student.json()["id"]
    assert student_body["user"]["role"] == "student"
    assert student_body["user"]["account"] == shared_text

    teacher_me = client.get("/me", headers=auth(teacher_body["access_token"])).json()
    student_me = client.get("/me", headers=auth(student_body["access_token"])).json()
    assert teacher_me["role"] == "teacher"
    assert teacher_me["account"] == shared_text
    assert student_me["role"] == "student"
    assert student_me["studentId"] == shared_text


def test_legacy_plaintext_login_works_without_auto_migration(
    client: TestClient, repo: Repository
) -> None:
    legacy = repo.create_user(
        role="teacher",
        account="legacy-teacher",
        name="历史教师",
        email="legacy@example.com",
        password="legacy-pass",
    )
    repo.commit()

    response = client.post(
        "/auth/login/teacher",
        json={"account": "legacy-teacher", "password": "legacy-pass"},
    )
    assert response.status_code == 200, response.text
    assert "password" not in response.json()["user"]
    repo.session.refresh(legacy)
    assert legacy.password == "legacy-pass"


def test_current_account_and_role_are_rechecked_on_each_request(
    client: TestClient, repo: Repository, world: dict[str, str]
) -> None:
    student_login = client.post(
        "/auth/login/teacher",
        json={"account": "SA", "password": PASSWORD},
    )
    assert student_login.status_code == 401

    token = teacher_token(repo, "teacher-a")
    teacher = repo.get_user(world["teacher_a"])
    assert teacher is not None
    with repo.transaction():
        teacher.role = "admin"
    stale = client.get("/me", headers=auth(token))
    assert stale.status_code == 401


def test_unverified_student_only_gets_me_and_verification_flow(
    client: TestClient,
    repo: Repository,
    mail: MailCapture,
    world: dict[str, str],
) -> None:
    token = student_token(repo, "SU")
    assert client.get("/me", headers=auth(token)).status_code == 200
    assert (
        client.put(
            "/me",
            headers=auth(token),
            json={"avatar": "data:image/png;base64,AA=="},
        ).status_code
        == 403
    )
    for path in ("/courses", "/assignments", "/submissions"):
        response = client.get(path, headers=auth(token))
        assert response.status_code == 403
        assert "验证" in response.json()["detail"]["message"]

    sent = client.post("/auth/email/send-code", headers=auth(token), json={})
    assert sent.status_code == 200, sent.text
    verified = client.post(
        "/auth/email/verify",
        headers=auth(token),
        json={"code": mail.latest_code(), "newPassword": "newpass123"},
    )
    assert verified.status_code == 200, verified.text
    refreshed_token = verified.json()["access_token"]
    assert refreshed_token != token
    # 旧令牌立即失效，客户端必须使用验证接口返回的新令牌继续访问。
    assert client.get("/courses", headers=auth(token)).status_code == 401
    refreshed_headers = auth(refreshed_token)
    assert client.get("/me", headers=refreshed_headers).status_code == 200
    assert client.get("/courses", headers=refreshed_headers).status_code == 200
    assert client.get("/me/assignments", headers=refreshed_headers).status_code == 200
    student = repo.get_user(world["unverified"])
    assert student is not None
    assert student.email_verified is True
    assert is_argon2id_hash(student.password)
    assert verify_password("newpass123", student.password)


def test_email_change_binds_new_address_until_verified(
    client: TestClient,
    repo: Repository,
    mail: MailCapture,
    world: dict[str, str],
) -> None:
    token = student_token(repo, "SA")
    student = repo.get_user(world["student_a"])
    assert student is not None

    direct = client.put(
        "/me",
        headers=auth(token),
        json={"email": "direct@example.com"},
    )
    assert direct.status_code == 400
    assert direct.json()["detail"]["error_code"] == "EMAIL_VERIFICATION_REQUIRED"
    repo.session.refresh(student)
    assert student.email == "sa@example.com"

    mail.fail = True
    failed = client.post(
        "/auth/email/send-code",
        headers=auth(token),
        json={"email": "failed@example.com"},
    )
    assert failed.status_code == 502
    repo.session.refresh(student)
    assert student.email == "sa@example.com"

    mail.fail = False
    sent = client.post(
        "/auth/email/send-code",
        headers=auth(token),
        json={"email": "new-sa@example.com"},
    )
    assert sent.status_code == 200, sent.text
    repo.session.refresh(student)
    assert student.email == "sa@example.com"
    assert mail.messages[-1][0] == "new-sa@example.com"

    wrong = client.post(
        "/auth/email/verify",
        headers=auth(token),
        json={"code": "000000", "newPassword": "changed123"},
    )
    assert wrong.status_code == 400
    repo.session.refresh(student)
    assert student.email == "sa@example.com"

    verified = client.post(
        "/auth/email/verify",
        headers=auth(token),
        json={"code": mail.latest_code(), "newPassword": "changed123"},
    )
    assert verified.status_code == 200, verified.text
    repo.session.refresh(student)
    assert student.email == "new-sa@example.com"
    assert student.email_verified is True
    assert verify_password("changed123", student.password)


def test_verification_service_matches_email_and_purpose() -> None:
    service = EmailVerificationService()
    code = service.generate(
        "user", now=0, email="a@example.com", purpose=EMAIL_PURPOSE_CHANGE
    )
    assert not service.verify(
        "user", code, now=1, email="b@example.com", purpose=EMAIL_PURPOSE_CHANGE
    )
    assert not service.verify(
        "user", code, now=1, email="a@example.com", purpose="other"
    )
    assert service.verify(
        "user", code, now=1, email="a@example.com", purpose=EMAIL_PURPOSE_CHANGE
    )
    assert not service.verify(
        "user", code, now=1, email="a@example.com", purpose=EMAIL_PURPOSE_CHANGE
    )


def test_teacher_scope_is_sql_filtered_and_cross_owner_writes_are_denied(
    client: TestClient, repo: Repository, world: dict[str, str]
) -> None:
    token = teacher_token(repo, "teacher-a")
    assert [row["id"] for row in client.get("/classes", headers=auth(token)).json()] == [
        world["class_a"]
    ]
    assert [row["id"] for row in client.get("/courses", headers=auth(token)).json()] == [
        world["course_a"]
    ]
    assert [
        row["id"] for row in client.get("/assignments", headers=auth(token)).json()
    ] == [world["assignment_a"]]
    assert [row["id"] for row in client.get("/submissions", headers=auth(token)).json()] == [
        world["sub_a"]
    ]
    students = client.get("/students", headers=auth(token)).json()
    assert {row["studentId"] for row in students} == {"SA", "SU"}

    assert (
        client.get(
            f"/classes/{world['class_b']}/students", headers=auth(token)
        ).status_code
        == 403
    )
    assert (
        client.put(
            f"/classes/{world['class_b']}",
            headers=auth(token),
            json={"school": "北大", "grade": "2026", "major": "计算机"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/courses",
            headers=auth(token),
            json={"semester": "2027 春", "name": "越权", "classId": world["class_b"]},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/assignments",
            headers=auth(token),
            json={
                "title": "越权作业",
                "content": "",
                "courseId": world["course_b"],
                "allowedFileTypes": [".pdf"],
                "maxFileSizeMB": 5,
                "deadline": "2029-01-01T10:00:00+08:00",
            },
        ).status_code
        == 403
    )
    assert (
        client.get(
            f"/courses/{world['course_b']}/submissions/export",
            headers=auth(token),
        ).status_code
        == 403
    )
    assert (
        client.get(
            f"/assignments/{world['assignment_b']}/submissions/export",
            headers=auth(token),
        ).status_code
        == 403
    )


def test_student_scope_and_submission_ownership(
    client: TestClient, repo: Repository, world: dict[str, str]
) -> None:
    token = student_token(repo, "SA")
    assert [row["id"] for row in client.get("/courses", headers=auth(token)).json()] == [
        world["course_a"]
    ]
    assert [
        row["id"] for row in client.get("/assignments", headers=auth(token)).json()
    ] == [world["assignment_a"]]
    assert [row["id"] for row in client.get("/submissions", headers=auth(token)).json()] == [
        world["sub_a"]
    ]

    other_submission = client.get(
        f"/submissions/{world['sub_a']}/file?storageId=own.pdf", headers=auth(token)
    )
    assert other_submission.status_code == 200
    # 他人提交 ID 需从数据库定位；该接口先校验归属，不泄露文件内容。
    with repo.transaction():
        other = repo.list_submissions(student_id=world["student_b"])[0]
    denied = client.get(
        f"/submissions/{other.id}/file?storageId=other.pdf", headers=auth(token)
    )
    assert denied.status_code == 403

    cross_submit = client.post(
        f"/assignments/{world['assignment_b']}/submissions",
        headers=auth(token),
        files={"files": ("report.pdf", b"ok", "application/pdf")},
        data={"comment": "越权"},
    )
    assert cross_submit.status_code == 403


def test_admin_global_scope_and_batch_result_row_ids(
    client: TestClient, repo: Repository, world: dict[str, str]
) -> None:
    token = teacher_token(repo)
    assert len(client.get("/classes", headers=auth(token)).json()) == 2
    assert len(client.get("/courses", headers=auth(token)).json()) == 2
    assert len(client.get("/assignments", headers=auth(token)).json()) == 2

    batch = client.post(
        "/users/batch",
        headers=auth(token),
        json={
            "records": [
                {
                    "role": "teacher",
                    "account": "batch-one",
                    "name": "批一",
                    "email": "b1@example.com",
                    "password": "alpha123",
                },
                {
                    "role": "teacher",
                    "account": "batch-one",
                    "name": "批一重复",
                    "email": "b1dup@example.com",
                    "password": "alpha456",
                },
                {
                    "role": "teacher",
                    "account": "batch-two",
                    "name": "批二",
                    "email": "b2@example.com",
                    "password": "beta456",
                },
            ]
        },
    )
    assert batch.status_code == 200, batch.text
    body = batch.json()
    assert body["success_count"] == 2
    assert body["failure_count"] == 1
    assert body["failures"][0]["row_id"] == 1
    first = AuthService(repo).login("batch-one", "alpha123", NOW)
    other = AuthService(repo).login("batch-two", "beta456", NOW)
    assert first.ok and other.ok


def test_student_batch_reports_student_id_or_index_and_unique_passwords(
    client: TestClient, repo: Repository, world: dict[str, str]
) -> None:
    token = teacher_token(repo, "teacher-a")
    response = client.post(
        f"/classes/{world['class_a']}/students/batch",
        headers=auth(token),
        json={
            "records": [
                {"studentId": "S900", "name": "批学生", "email": "", "password": "stu900"},
                {"studentId": "S900", "name": "重复", "email": "", "password": "stu901"},
                {"studentId": "S902", "name": "缺口令", "email": "", "password": ""},
            ]
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success_count"] == 1
    assert body["failure_count"] == 2
    assert [failure["row_id"] for failure in body["failures"]] == ["S900", "S902"]
    stored = repo.get_student_by_school_and_id("清华", "S900")
    assert stored is not None and is_argon2id_hash(stored.password)
    login = AuthService(repo).login_student("清华", "S900", "stu900", NOW)
    assert login.ok


def test_student_id_uniqueness_is_scoped_to_school(
    client: TestClient, repo: Repository, world: dict[str, str]
) -> None:
    teacher_b = teacher_token(repo, "teacher-b")
    cross_school = client.post(
        f"/classes/{world['class_b']}/students",
        headers=auth(teacher_b),
        json={"studentId": "SA", "name": "北大学生", "email": "", "password": "other123"},
    )
    assert cross_school.status_code == 200, cross_school.text

    teacher_a = teacher_token(repo, "teacher-a")
    same_school = client.post(
        f"/classes/{world['class_a']}/students",
        headers=auth(teacher_a),
        json={"studentId": "SA", "name": "重复", "email": "", "password": "other123"},
    )
    assert same_school.status_code == 409


def test_assignment_size_type_and_association_validation(
    client: TestClient, repo: Repository, world: dict[str, str]
) -> None:
    token = teacher_token(repo, "teacher-a")
    base = {
        "title": "校验作业",
        "content": "",
        "courseId": world["course_a"],
        "allowedFileTypes": [".pdf"],
        "maxFileSizeMB": 5,
        "deadline": "2029-01-01T10:00:00+08:00",
    }
    too_large = client.post(
        "/assignments", headers=auth(token), json={**base, "maxFileSizeMB": 501}
    )
    assert too_large.status_code == 400
    bad_type = client.post(
        "/assignments",
        headers=auth(token),
        json={**base, "allowedFileTypes": [".exe"]},
    )
    assert bad_type.status_code == 400
    missing_course = client.post(
        "/assignments",
        headers=auth(token),
        json={**base, "courseId": "missing"},
    )
    assert missing_course.status_code == 404
    boundary = client.post(
        "/assignments",
        headers=auth(token),
        json={**base, "maxFileSizeMB": 500, "allowedFileTypes": ["PDF"]},
    )
    assert boundary.status_code == 200, boundary.text
    assert boundary.json()["allowedFileTypes"] == [".pdf"]
    assert boundary.json()["maxFileSizeMB"] == 500


def test_last_admin_and_in_use_teacher_are_protected(
    client: TestClient, repo: Repository, world: dict[str, str]
) -> None:
    token = teacher_token(repo)
    delete_admin = client.delete(f"/users/{world['admin']}", headers=auth(token))
    assert delete_admin.status_code == 403
    demote_admin = client.put(
        f"/users/{world['admin']}",
        headers=auth(token),
        json={
            "role": "teacher",
            "account": "admin",
            "name": "管理员",
            "email": "admin@example.com",
            "password": "",
        },
    )
    assert demote_admin.status_code == 403
    delete_teacher = client.delete(
        f"/users/{world['teacher_a']}", headers=auth(token)
    )
    assert delete_teacher.status_code == 403
    change_teacher_role = client.put(
        f"/users/{world['teacher_a']}",
        headers=auth(token),
        json={
            "role": "admin",
            "account": "teacher-a",
            "name": "教师甲",
            "email": "ta@example.com",
            "password": "",
        },
    )
    assert change_teacher_role.status_code == 403


def test_create_admin_cli_hashes_password_and_can_login(tmp_path) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'fresh.db'}"
    result = create_initial_admin(
        account="root-admin",
        password="rootpass123",
        email="root@example.com",
        name="初始管理员",
        database_url=database_url,
    )
    assert result == 0

    engine = create_db_engine(database_url)
    session = create_session_factory(engine)()
    repo = Repository(session)
    stored = repo.get_user_by_account("root-admin", roles=("admin", "teacher"))
    assert stored is not None and is_argon2id_hash(stored.password)
    login = AuthService(repo).login("root-admin", "rootpass123", NOW)
    assert login.ok and login.token
    session.close()
    engine.dispose()


def test_offline_password_migration_is_explicit_and_verified(tmp_path) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'offline.db'}"
    engine = create_db_engine(database_url)
    Base.metadata.create_all(engine)
    repo = Repository(create_session_factory(engine)())
    with repo.transaction():
        legacy = repo.create_user(
            role="teacher",
            account="legacy",
            email="legacy@example.com",
            password="legacy-pass",
        )
        hashed = repo.create_user(
            role="admin",
            account="hashed",
            email="hashed@example.com",
            password=hash_password(PASSWORD),
        )
    repo.session.close()
    engine.dispose()

    dry = migrate_passwords(database_url, apply=False)
    assert dry.pending_plaintext == 1
    assert dry.already_hashed == 1

    applied = migrate_passwords(database_url, apply=True)
    assert applied.migrated == 1
    assert applied.pending_plaintext == 0

    check_engine = create_db_engine(database_url)
    check_session = create_session_factory(check_engine)()
    migrated = check_session.get(type(legacy), legacy.id)
    untouched = check_session.get(type(hashed), hashed.id)
    assert migrated is not None and is_argon2id_hash(migrated.password)
    assert verify_password("legacy-pass", migrated.password)
    assert untouched is not None and verify_password(PASSWORD, untouched.password)
    check_session.close()
    check_engine.dispose()


def test_production_secret_key_fails_closed() -> None:
    with pytest.raises(RuntimeError):
        validate_secret_key_configuration(
            secret_key="change-me-in-production", environment="production"
        )
    strong = "x" * 32
    assert (
        validate_secret_key_configuration(secret_key=strong, environment="production")
        == strong
    )
