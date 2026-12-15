"""读取扩展的性能回归：固定查询形态、空闲零写和并发列表基线。

容量 SLA 仍由 ``tools/extension_capacity.py`` 的 5 分钟独立进程测试给出；
这里的快速回归用于防止 hot path 重新引入逐请求扩展表探测、空队列写锁、
逐班/逐作业相关子查询或后台执行器空转。
"""

from __future__ import annotations

import json
import math
import statistics
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, insert
from sqlalchemy.engine import Engine

from app.api.deps import CurrentUser, get_current_user, get_repository, now_provider
from app.api.overview_queries import (
    load_assignment_summaries,
    load_assignment_summary_json,
    load_class_summaries,
    load_class_summary_json,
)
from app.db import Base, create_db_engine, create_session_factory
from app.main import create_app
from app.models import Assignment, Class, Course, Submission, User
from app.repository import Repository
from app.services.export_job_service import ExportJobService
from app.services.transfer_service import TransferLimits

NOW = datetime(2026, 12, 14, 12, 0, 0)


@contextmanager
def capture_statements(engine: Engine) -> Iterator[list[tuple[str, Any]]]:
    statements: list[tuple[str, Any]] = []

    def record(
        _connection: Any,
        _cursor: Any,
        statement: str,
        parameters: Any,
        _context: Any,
        _many: Any,
    ) -> None:
        statements.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", record)


def _is_write(statement: str) -> bool:
    command = statement.lstrip().split(None, 1)[0].upper()
    return command in {"INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "ALTER"}


def _is_schema_probe(statement: str) -> bool:
    upper = statement.upper()
    return (
        "SQLITE_MASTER" in upper
        or "TABLE_INFO" in upper
        or ("CREATE" in upper and "TABLE" in upper)
        or ("CREATE" in upper and "INDEX" in upper)
    )


@pytest.fixture(scope="module")
def performance_environment(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    root = tmp_path_factory.mktemp("read-performance")
    engine = create_db_engine(f"sqlite+pysqlite:///{root / 'performance.db'}")
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)

    class_rows: list[dict[str, Any]] = []
    student_rows: list[dict[str, Any]] = []
    course_rows: list[dict[str, Any]] = []
    assignment_rows: list[dict[str, Any]] = []
    submission_rows: list[dict[str, Any]] = []
    teacher_id = uuid.uuid4().hex
    created = NOW - timedelta(days=1)

    for class_index in range(30):
        class_id = uuid.uuid4().hex
        class_rows.append(
            {
                "id": class_id,
                "school": "性能合成大学",
                "grade": "2026",
                "major": f"专业{class_index:02d}",
                "logo": None,
                "teacher_id": teacher_id,
                "created_at": created,
            }
        )
        course_id = uuid.uuid4().hex
        course_rows.append(
            {
                "id": course_id,
                "semester": "2026 秋",
                "name": f"课程{class_index:02d}",
                "class_id": class_id,
                "teacher_id": teacher_id,
                "created_at": created,
            }
        )
        assignment_ids: list[str] = []
        for assignment_index in range(10):
            assignment_id = uuid.uuid4().hex
            assignment_ids.append(assignment_id)
            assignment_rows.append(
                {
                    "id": assignment_id,
                    "title": f"作业{class_index:02d}-{assignment_index:02d}",
                    "content": "合成性能测试正文",
                    "course_id": course_id,
                    "allowed_extensions": [".pdf"],
                    "max_file_size_mb": 20,
                    "deadline": NOW + timedelta(days=30),
                    "created_at": created,
                }
            )
        for student_index in range(50):
            student_id = uuid.uuid4().hex
            student_rows.append(
                {
                    "id": student_id,
                    "role": "student",
                    "account": f"P{class_index:03d}S{student_index:03d}",
                    "name": f"学生{class_index:03d}-{student_index:03d}",
                    "email": None,
                    "password": "not-used-by-performance-regression",
                    "avatar": None,
                    "email_verified": True,
                    "created_at": created,
                    "student_id": f"P{class_index:03d}S{student_index:03d}",
                    "class_id": class_id,
                }
            )
            for assignment_id in assignment_ids:
                submission_rows.append(
                    {
                        "id": uuid.uuid4().hex,
                        "student_id": student_id,
                        "assignment_id": assignment_id,
                        "files": [],
                        "comment": "",
                        "submitted_at": NOW,
                    }
                )

    with factory() as session:
        session.execute(
            insert(User).values(
                id=teacher_id,
                role="teacher",
                account="performance-teacher",
                name="性能教师",
                email=None,
                password="not-used-by-performance-regression",
                avatar=None,
                email_verified=True,
                created_at=created,
                student_id=None,
                class_id=None,
            )
        )
        session.execute(insert(Class), class_rows)
        session.execute(insert(User), student_rows)
        session.execute(insert(Course), course_rows)
        session.execute(insert(Assignment), assignment_rows)
        session.execute(insert(Submission), submission_rows)
        session.commit()

    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        role="admin", account="performance-admin", user_id=teacher_id
    )

    def repository_dependency() -> Iterator[Repository]:
        session = factory()
        try:
            yield Repository(session)
        finally:
            session.close()

    app.dependency_overrides[get_repository] = repository_dependency
    app.dependency_overrides[now_provider] = lambda: NOW
    try:
        with TestClient(app) as client:
            yield {
                "client": client,
                "engine": engine,
                "factory": factory,
                "counts": {
                    "classes": len(class_rows),
                    "students": len(student_rows),
                    "assignments": len(assignment_rows),
                    "submissions": len(submission_rows),
                },
            }
    finally:
        engine.dispose()


def test_summary_queries_are_set_based_and_hit_extension_indexes(
    performance_environment: dict[str, Any],
) -> None:
    factory = performance_environment["factory"]
    engine = performance_environment["engine"]
    with factory() as session:
        with capture_statements(engine) as class_sql:
            classes = load_class_summaries(session, teacher_id=None)
        with capture_statements(engine) as assignment_sql:
            assignments = load_assignment_summaries(session, teacher_id=None)
        with capture_statements(engine) as class_json_sql:
            class_payload = load_class_summary_json(
                session,
                teacher_id=None,
                server_now="2026-12-14T12:00:00+08:00",
            )
        with capture_statements(engine) as json_sql:
            payload = load_assignment_summary_json(
                session,
                teacher_id=None,
                server_now="2026-12-14T12:00:00+08:00",
            )

        assert len(class_sql) == 1
        assert len(assignment_sql) == 1
        assert len(class_json_sql) == 1
        assert len(json_sql) == 1
        assert len(classes) == 30
        assert len(assignments) == 300
        assert (classes[0].student_count, classes[0].course_count) == (50, 1)
        assert (classes[0].assignment_count, classes[0].submission_count) == (10, 500)
        assert (assignments[0].student_count, assignments[0].submitted_count) == (50, 50)
        assert class_payload is not None
        decoded_classes = json.loads(class_payload)
        assert decoded_classes["serverNow"] == "2026-12-14T12:00:00+08:00"
        assert decoded_classes["totals"] == {
            "classCount": 30,
            "studentCount": 1500,
            "courseCount": 30,
            "assignmentCount": 300,
            "submissionCount": 15000,
        }
        assert [item["id"] for item in decoded_classes["classes"]] == [
            item.clazz.id for item in classes
        ]
        assert set(decoded_classes["classes"][0]) == {
            "id",
            "school",
            "grade",
            "major",
            "logo",
            "teacherId",
            "teacherName",
            "createdAt",
            "studentCount",
            "courseCount",
            "assignmentCount",
            "submissionCount",
        }
        assert payload is not None
        decoded = json.loads(payload)
        assert decoded["serverNow"] == "2026-12-14T12:00:00+08:00"
        assert len(decoded["assignments"]) == 300
        assert [item["id"] for item in decoded["assignments"]] == [
            item.id for item in assignments
        ]
        assert set(decoded["assignments"][0]) == {
            "id",
            "title",
            "content",
            "courseId",
            "allowedFileTypes",
            "maxFileSizeMB",
            "deadline",
            "createdAt",
            "courseName",
            "teacherName",
            "classId",
            "studentCount",
            "submittedCount",
            "missingCount",
        }

        for statement, parameters in (
            class_sql[0],
            assignment_sql[0],
            class_json_sql[0],
            json_sql[0],
        ):
            with engine.connect() as connection:
                plan = connection.exec_driver_sql(
                    "EXPLAIN QUERY PLAN " + statement, parameters
                ).all()
            details = "\n".join(str(row[-1]) for row in plan)
            assert "MATERIALIZE" in details
            assert "CORRELATED SCALAR SUBQUERY" not in details
            assert "ix_users_class_role" in details
            assert "ix_submissions_assignment_student" in details


def test_empty_export_job_polling_does_not_probe_schema_write_or_start_executor(
    performance_environment: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.api.routes.export_jobs as export_routes

    client: TestClient = performance_environment["client"]
    engine: Engine = performance_environment["engine"]
    scheduled: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        export_routes,
        "schedule_inline_export_jobs",
        lambda *args, **kwargs: scheduled.append(args) or True,
    )

    # First use is allowed to execute lazy extension DDL exactly once.
    assert client.get("/export-jobs").status_code == 200
    with capture_statements(engine) as statements:
        for _ in range(12):
            response = client.get("/export-jobs")
            assert response.status_code == 200
            assert response.json()["items"] == []

    assert scheduled == []
    assert not any(_is_write(statement) for statement, _parameters in statements)
    # A request still inspects core identity tables for backward compatibility;
    # the removed per-request export-schema probe would add one more inspection
    # to every request.
    probes = [statement for statement, _parameters in statements if _is_schema_probe(statement)]
    assert len(probes) <= 12


def test_empty_queue_claim_is_read_only(
    performance_environment: dict[str, Any],
) -> None:
    factory = performance_environment["factory"]
    engine: Engine = performance_environment["engine"]
    with factory() as session:
        service = ExportJobService(
            engine,
            storage=object(),  # process_one is not entered for an empty queue
            limits=TransferLimits(export_temp_dir=str(engine.url.database) + "-exports"),
        )
        service.store.ensure_schema()
        with capture_statements(engine) as statements:
            assert service.store.claim_next(worker_id="empty-probe", lease_seconds=60) is None

    assert statements
    assert not any(_is_write(statement) for statement, _parameters in statements)


def test_twenty_concurrent_list_reads_remain_successful_and_bounded(
    performance_environment: dict[str, Any],
) -> None:
    client: TestClient = performance_environment["client"]
    paths = ("/classes/summary", "/assignments/summary", "/users", "/export-jobs")

    def request(worker_index: int) -> tuple[int, float]:
        path = paths[worker_index % len(paths)]
        started = time.perf_counter()
        response = client.get(path)
        elapsed_ms = (time.perf_counter() - started) * 1000
        return response.status_code, elapsed_ms

    with ThreadPoolExecutor(max_workers=20, thread_name_prefix="read-regression") as pool:
        results = list(pool.map(request, range(80)))

    assert all(status == 200 for status, _elapsed in results)
    ordered = sorted(elapsed for _status, elapsed in results)
    p95 = ordered[math.ceil(len(ordered) * 0.95) - 1]
    # This short regression catches multi-second lock storms.  The authoritative
    # 20-concurrency/300-second/300 ms p95 acceptance is the separate capacity tool.
    assert statistics.median(ordered) < 300
    assert p95 < 1000
