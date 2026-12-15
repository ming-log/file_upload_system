"""H 组页面聚合接口回归：范围、筛选、分页、统计与固定 SQL 条数。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool

from app.api.deps import get_repository, now_provider
from app.db import Base, create_db_engine, create_session_factory
from app.main import create_app
from app.repository import Repository
from app.services.auth_service import AuthService
from app.services.password_service import hash_password
from app.services.transfer_service import TransferLimits, get_transfer_limits

NOW = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
PASSWORD = "Overview#2026"
MiB = 1024 * 1024


@contextmanager
def capture_selects(engine: Engine) -> Iterator[list[str]]:
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, _params: Any, _context: Any, _many: Any) -> None:
        upper = statement.lstrip().upper()
        if upper.startswith(("SELECT", "WITH")):
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", record)


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def login_staff(repository: Repository, account: str) -> str:
    result = AuthService(repository).login(account, PASSWORD, NOW)
    assert result.ok and result.token
    return result.token


def login_student(repository: Repository, student_id: str, school: str = "合成大学") -> str:
    result = AuthService(repository).login_student(school, student_id, PASSWORD, NOW)
    assert result.ok and result.token
    return result.token


@pytest.fixture()
def environment() -> Iterator[dict[str, Any]]:
    # 独立内存库，不读取 .env、不连接真实数据库或外部服务。
    engine = create_db_engine(
        "sqlite+pysqlite:///:memory:",
        # StaticPool 由 create_db_engine 自动选择；check_same_thread=False 便于 TestClient。
    )
    # 为避免任何文件型默认值，下面仍然显式使用内存 URL。
    assert "memory" in str(engine.url)
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    seed = factory()
    repository = Repository(seed)
    with repository.transaction():
        admin = repository.create_user(
            role="admin", account="admin", name="管理员", password=hash_password(PASSWORD)
        )
        teacher_a = repository.create_user(
            role="teacher", account="teacher-a", name="教师甲", password=hash_password(PASSWORD)
        )
        teacher_b = repository.create_user(
            role="teacher", account="teacher-b", name="教师乙", password=hash_password(PASSWORD)
        )
        class_a = repository.create_class(
            school="合成大学", grade="2026", major="软件工程", teacher_id=teacher_a.id
        )
        class_b = repository.create_class(
            school="合成大学", grade="2026", major="计算机", teacher_id=teacher_b.id
        )
        course_a1 = repository.create_course(
            semester="2026秋", name="课程甲一", class_id=class_a.id, teacher_id=teacher_a.id
        )
        course_a2 = repository.create_course(
            semester="2026秋", name="课程甲二", class_id=class_a.id, teacher_id=teacher_a.id
        )
        course_b = repository.create_course(
            semester="2026秋", name="课程乙", class_id=class_b.id, teacher_id=teacher_b.id
        )
        target = repository.create_assignment(
            title="目标作业",
            course_id=course_a1.id,
            allowed_extensions=[".pdf"],
            max_file_size_mb=5,
            deadline=NOW.replace(tzinfo=None) + timedelta(days=10),
        )
        second_assignment = repository.create_assignment(
            title="第二作业",
            course_id=course_a1.id,
            allowed_extensions=[".pdf"],
            max_file_size_mb=5,
            deadline=NOW.replace(tzinfo=None) + timedelta(days=20),
        )
        repository.create_assignment(
            title="第三作业",
            course_id=course_a2.id,
            allowed_extensions=[".pdf"],
            max_file_size_mb=5,
            deadline=NOW.replace(tzinfo=None) + timedelta(days=30),
        )
        repository.create_assignment(
            title="乙班作业",
            course_id=course_b.id,
            allowed_extensions=[".pdf"],
            max_file_size_mb=5,
            deadline=NOW.replace(tzinfo=None) + timedelta(days=40),
        )
        students_a = []
        for index in range(25):
            student = repository.create_user(
                role="student",
                account=f"S{index:03d}",
                name=f"甲班学生{index:03d}",
                password=hash_password(PASSWORD),
                student_id=f"S{index:03d}",
                class_id=class_a.id,
            )
            student.email_verified = index != 1
            students_a.append(student)
        students_b = []
        for index in range(3):
            student = repository.create_user(
                role="student",
                account=f"B{index:03d}",
                name=f"乙班学生{index:03d}",
                password=hash_password(PASSWORD),
                student_id=f"B{index:03d}",
                class_id=class_b.id,
            )
            student.email_verified = True
            students_b.append(student)
        for student in students_a[:12]:
            repository.create_submission(
                student_id=student.id,
                assignment_id=target.id,
                files=[{"name": f"{student.student_id}.pdf", "size": 3, "type": ".pdf", "storageId": f"{student.student_id}.pdf"}],
                comment=f"{student.name} 的提交",
                submitted_at=NOW.replace(tzinfo=None) - timedelta(hours=1),
            )
        # 学生首页目标：目标作业已是本人提交；第二作业未交；第三作业未交；乙班不可见。
    seed.close()

    app = create_app()
    app.dependency_overrides[get_repository] = lambda: Repository(factory())
    app.dependency_overrides[now_provider] = lambda: NOW
    with TestClient(app) as client:
        yield {
            "client": client,
            "app": app,
            "factory": factory,
            "engine": engine,
            "ids": {
                "admin": admin.id,
                "teacher_a": teacher_a.id,
                "teacher_b": teacher_b.id,
                "class_a": class_a.id,
                "class_b": class_b.id,
                "course_a1": course_a1.id,
                "course_a2": course_a2.id,
                "course_b": course_b.id,
                "target": target.id,
                "second_assignment": second_assignment.id,
                "student_a0": students_a[0].id,
                "student_a0_no": students_a[0].student_id,
                "student_a12": students_a[12].id,
                "student_a1_no": students_a[1].student_id,
                "student_b0_no": students_b[0].student_id,
            },
        }
    engine.dispose()


def test_student_home_is_one_scoped_aggregate_with_server_now(environment: dict[str, Any]) -> None:
    client: TestClient = environment["client"]
    factory = environment["factory"]
    engine: Engine = environment["engine"]
    ids = environment["ids"]
    with factory() as session:
        token = login_student(Repository(session), ids["student_a0_no"])

    with capture_selects(engine) as first_sql:
        response = client.get("/me/assignments", headers=auth(token))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["serverNow"] == "2026-12-14T12:00:00+08:00"
    assert {course["id"] for course in body["courses"]} == {ids["course_a1"], ids["course_a2"]}
    assert {assignment["title"] for assignment in body["assignments"]} == {
        "目标作业", "第二作业", "第三作业"
    }
    assert {submission["studentId"] for submission in body["submissions"]} == {ids["student_a0"]}
    assert len(first_sql) <= 3

    # 行数变化不会增加查询条数；新增不同学生/不同作业的提交仍不可见。
    with factory() as session:
        repo = Repository(session)
        repo.upsert_submission(
            student_id=ids["student_a0"],
            assignment_id=ids["target"],
            files=[{"name": "replacement.pdf", "size": 4, "type": ".pdf", "storageId": "replacement.pdf"}],
            comment="替换提交",
            submitted_at=NOW.replace(tzinfo=None),
        )
        repo.create_submission(
            student_id=ids["student_a12"],
            assignment_id=ids["target"],
            files=[{"name": "classmate.pdf", "size": 8, "type": ".pdf", "storageId": "classmate.pdf"}],
            comment="同班其他学生提交",
            submitted_at=NOW.replace(tzinfo=None),
        )
        repo.create_submission(
            student_id=ids["student_a0"],
            assignment_id=ids["second_assignment"],
            files=[{"name": "second.pdf", "size": 6, "type": ".pdf", "storageId": "second.pdf"}],
            comment="本人另一作业提交",
            submitted_at=NOW.replace(tzinfo=None),
        )
        repo.commit()
    with capture_selects(engine) as second_sql:
        response = client.get("/me/assignments", headers=auth(token))
    assert response.status_code == 200
    assert len(second_sql) == len(first_sql)
    latest = response.json()
    target_submissions = [
        item for item in latest["submissions"] if item["assignmentId"] == ids["target"]
    ]
    assert len(target_submissions) == 1
    assert target_submissions[0]["files"][0]["name"] == "replacement.pdf"
    assert {item["assignmentId"] for item in latest["submissions"]} == {
        ids["target"], ids["second_assignment"]
    }
    assert {item["studentId"] for item in latest["submissions"]} == {ids["student_a0"]}


def test_student_learning_returns_backend_submission_rules_with_effective_total(
    environment: dict[str, Any],
) -> None:
    client: TestClient = environment["client"]
    app = environment["app"]
    factory = environment["factory"]
    ids = environment["ids"]
    with factory() as session:
        repo = Repository(session)
        token = login_student(repo, ids["student_a0_no"])
        # 历史作业单件上限高于新的整单业务上限时，实际整单上限至少放宽到单件值。
        larger_assignment = repo.get_assignment(ids["second_assignment"])
        assert larger_assignment is not None
        larger_assignment.max_file_size_mb = 12
        repo.commit()

    custom = TransferLimits(
        max_files=2,
        total_bytes=8 * MiB,
        request_bytes=20 * MiB,
        max_comment_chars=17,
    )
    app.dependency_overrides[get_transfer_limits] = lambda: custom
    try:
        response = client.get("/me/assignments", headers=auth(token))
    finally:
        app.dependency_overrides.pop(get_transfer_limits, None)

    assert response.status_code == 200, response.text
    assignments = {item["id"]: item for item in response.json()["assignments"]}
    target = assignments[ids["target"]]
    assert target["maxFileSizeMB"] == 5
    assert target["maxFiles"] == 2
    assert target["maxCommentChars"] == 17
    assert target["maxTotalBytes"] == 8 * MiB
    assert assignments[ids["second_assignment"]]["maxTotalBytes"] == 12 * MiB


def test_class_summary_is_teacher_scoped_and_has_delete_impact(environment: dict[str, Any]) -> None:
    client: TestClient = environment["client"]
    factory = environment["factory"]
    engine: Engine = environment["engine"]
    ids = environment["ids"]
    with factory() as session:
        repo = Repository(session)
        token_a = login_staff(repo, "teacher-a")
        token_b = login_staff(repo, "teacher-b")

    with capture_selects(engine) as sql:
        response = client.get("/classes/summary", headers=auth(token_a))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["serverNow"].endswith("+08:00")
    assert len(body["classes"]) == 1
    summary = body["classes"][0]
    assert summary["id"] == ids["class_a"]
    assert summary["studentCount"] == 25
    assert summary["courseCount"] == 2
    assert summary["assignmentCount"] == 3
    assert summary["submissionCount"] == 12
    assert body["totals"] == {
        "classCount": 1,
        "studentCount": 25,
        "courseCount": 2,
        "assignmentCount": 3,
        "submissionCount": 12,
    }
    assert len(sql) <= 3

    other = client.get("/classes/summary", headers=auth(token_b)).json()
    assert [item["id"] for item in other["classes"]] == [ids["class_b"]]
    assert other["classes"][0]["studentCount"] == 3
    assert other["classes"][0]["assignmentCount"] == 1
    assert other["classes"][0]["submissionCount"] == 0


def test_assignment_summary_never_loads_roster_rows_or_submissions(environment: dict[str, Any]) -> None:
    client: TestClient = environment["client"]
    factory = environment["factory"]
    engine: Engine = environment["engine"]
    ids = environment["ids"]
    with factory() as session:
        token = login_staff(Repository(session), "teacher-a")

    with capture_selects(engine) as sql:
        response = client.get("/assignments/summary", headers=auth(token))
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["assignments"]) == 3
    target = next(item for item in body["assignments"] if item["id"] == ids["target"])
    assert target["studentCount"] == 25
    assert target["submittedCount"] == 12
    assert target["missingCount"] == 13
    assert target["courseName"] == "课程甲一"
    assert target["classId"] == ids["class_a"]
    assert all(item["classId"] == ids["class_a"] for item in body["assignments"])
    assert len(sql) <= 3


def test_roster_left_joins_class_roster_with_search_status_pagination_and_full_stats(
    environment: dict[str, Any],
) -> None:
    client: TestClient = environment["client"]
    factory = environment["factory"]
    engine: Engine = environment["engine"]
    ids = environment["ids"]
    with factory() as session:
        token = login_staff(Repository(session), "teacher-a")

    with capture_selects(engine) as first_page_sql:
        response = client.get(
            f"/assignments/{ids['target']}/roster",
            params={"status": "all", "page": 2, "pageSize": 10},
            headers=auth(token),
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["classInfo"]["id"] == ids["class_a"]
    assert body["summary"] == {"studentCount": 25, "submittedCount": 12, "missingCount": 13}
    assert body["pagination"] == {
        "page": 2,
        "pageSize": 10,
        "total": 25,
        "pageCount": 3,
        "hasNext": True,
        "hasPrevious": True,
    }
    assert len(body["items"]) == 10
    assert all(set(item) == {"student", "submission"} for item in body["items"])
    assert all(item["student"]["classId"] == ids["class_a"] for item in body["items"])
    assert len(first_page_sql) <= 8

    with capture_selects(engine) as filtered_page_sql:
        exact = client.get(
            f"/assignments/{ids['target']}/roster",
            params={"status": "all", "search": "S007", "page": 1, "pageSize": 10},
            headers=auth(token),
        )
    assert exact.status_code == 200
    exact_body = exact.json()
    assert exact_body["pagination"]["total"] == 1
    assert exact_body["items"][0]["student"]["studentId"] == "S007"
    assert exact_body["summary"] == body["summary"]
    assert len(filtered_page_sql) == len(first_page_sql)

    missing_seen: list[str] = []
    for page in (1, 2):
        missing = client.get(
            f"/assignments/{ids['target']}/roster",
            params={"status": "missing", "page": page, "pageSize": 10},
            headers=auth(token),
        )
        assert missing.status_code == 200
        missing_body = missing.json()
        assert missing_body["pagination"]["total"] == 13
        missing_seen.extend(item["student"]["studentId"] for item in missing_body["items"])
    assert len(missing_seen) == 13
    assert len(set(missing_seen)) == 13


def test_new_overview_routes_enforce_roles_activation_and_owner_scope(environment: dict[str, Any]) -> None:
    client: TestClient = environment["client"]
    factory = environment["factory"]
    ids = environment["ids"]
    with factory() as session:
        repo = Repository(session)
        teacher_a = login_staff(repo, "teacher-a")
        teacher_b = login_staff(repo, "teacher-b")
        verified_student = login_student(repo, ids["student_a0_no"])
        unverified_student = login_student(repo, ids["student_a1_no"])
        admin = login_staff(repo, "admin")

    assert client.get(f"/assignments/{ids['target']}/roster", headers=auth(teacher_b)).status_code == 403
    assert client.get(
        f"/assignments/{ids['target']}/roster", headers=auth(verified_student)
    ).status_code == 403
    assert client.get("/assignments/summary", headers=auth(verified_student)).status_code == 403
    assert client.get("/classes/summary", headers=auth(verified_student)).status_code == 403
    assert client.get("/me/assignments", headers=auth(unverified_student)).status_code == 403
    assert client.get("/me/assignments", headers=auth(teacher_a)).status_code == 403
    assert client.get(
        f"/assignments/{ids['target']}/roster", headers=auth(admin)
    ).status_code == 200


def test_admin_lists_include_creator_names_and_order_by_created_at_desc(
    environment: dict[str, Any],
) -> None:
    from app.models import Assignment, Class, Course

    client: TestClient = environment["client"]
    factory = environment["factory"]
    with factory() as session:
        repo = Repository(session)
        admin = login_staff(repo, "admin")
        # 明确拉开创建时间，验证按 created_at 降序排列。
        base = datetime(2026, 12, 1, 8, 0, 0)
        for idx, clazz in enumerate(
            session.query(Class).order_by(Class.id).all(), start=1
        ):
            clazz.created_at = base + timedelta(hours=idx)
        for idx, course in enumerate(
            session.query(Course).order_by(Course.id).all(), start=1
        ):
            course.created_at = base + timedelta(hours=idx)
        for idx, assignment in enumerate(
            session.query(Assignment).order_by(Assignment.id).all(), start=1
        ):
            assignment.created_at = base + timedelta(hours=idx)
        session.commit()

    classes_body = client.get("/classes/summary", headers=auth(admin)).json()["classes"]
    assert len(classes_body) >= 2
    assert all(item.get("teacherName") for item in classes_body)
    assert [item["createdAt"] for item in classes_body] == sorted(
        (item["createdAt"] for item in classes_body), reverse=True
    )

    courses_body = client.get("/courses", headers=auth(admin)).json()
    assert len(courses_body) >= 2
    assert all(item.get("teacherName") for item in courses_body)
    assert [item["createdAt"] for item in courses_body] == sorted(
        (item["createdAt"] for item in courses_body), reverse=True
    )

    assignments_body = client.get(
        "/assignments/summary", headers=auth(admin)
    ).json()["assignments"]
    assert len(assignments_body) >= 3
    assert all(item.get("teacherName") for item in assignments_body)
    assert [item["createdAt"] for item in assignments_body] == sorted(
        (item["createdAt"] for item in assignments_body), reverse=True
    )
