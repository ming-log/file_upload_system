"""SQLite identity constraints, explicit migration, indexes and concurrency."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from app.api.deps import get_repository, now_provider
from app.db import (
    create_all,
    create_db_engine,
    create_session_factory,
    normalize_database_url,
)
from app.db_constraints import (
    DatabaseConstraintConflict,
    StudentSchoolKey,
    normalize_school_key,
)
from app.main import create_app
from app.migrate_database import MigrationError, upgrade_database
from app.models import User
from app.repository import Repository
from app.services.auth_service import AuthService
from app.services.password_service import hash_password

NOW = datetime(2024, 1, 1, 12)
PASSWORD = "database-pass"


def _url(path: Path) -> str:
    return f"sqlite+pysqlite:///{path}"


def _repository(database_url: str) -> tuple[Engine, Repository]:
    engine = create_db_engine(database_url)
    create_all(engine)
    session = create_session_factory(engine)()
    return engine, Repository(session)


def _seed_staff_and_classes(repo: Repository) -> tuple[User, object, object]:
    with repo.transaction():
        admin = repo.create_user(
            role="admin",
            account="root",
            name="管理员",
            email="root@example.com",
            password=hash_password(PASSWORD),
        )
        class_a = repo.create_class(
            school="甲大学", grade="2026", major="计算机", teacher_id=admin.id
        )
        class_b = repo.create_class(
            school="乙大学", grade="2026", major="软件", teacher_id=admin.id
        )
    return admin, class_a, class_b


def _client(repo: Repository) -> TestClient:
    app = create_app()
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[now_provider] = lambda: NOW
    return TestClient(app)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_postgres_url_alias_uses_explicit_psycopg_dialect() -> None:
    assert normalize_database_url(
        "postgresql://user:pass@127.0.0.1:5432/homework"
    ) == "postgresql+psycopg://user:pass@127.0.0.1:5432/homework"


def test_staff_and_student_namespaces_allow_same_text_and_login_independently(
    tmp_path: Path,
) -> None:
    engine, repo = _repository(_url(tmp_path / "identity.db"))
    try:
        admin, class_a, _ = _seed_staff_and_classes(repo)
        with repo.transaction():
            repo.create_user(
                role="teacher",
                account="2026001",
                name="教师",
                email="teacher@example.com",
                password="teacher-pass",
            )
            repo.create_user(
                role="student",
                account="2026001",
                name="学生",
                email="student@example.com",
                password="student-pass",
                student_id="2026001",
                class_id=class_a.id,
            )

        staff_login = AuthService(repo).login("2026001", "teacher-pass", NOW)
        student_login = AuthService(repo).login_student(
            "甲大学", "2026001", "student-pass", NOW
        )
        assert staff_login.ok and staff_login.role == "teacher"
        assert student_login.ok and student_login.role == "student"

        with pytest.raises(DatabaseConstraintConflict) as duplicate:
            with repo.transaction():
                repo.create_user(
                    role="admin",
                    account="2026001",
                    name="重复教师",
                    email="duplicate@example.com",
                    password="another-pass",
                )
        assert duplicate.value.error_code.value == "DUPLICATE_ACCOUNT"

        token = AuthService(repo).login("root", PASSWORD, NOW).token
        assert token is not None
        with _client(repo) as client:
            duplicate_staff = client.post(
                "/users",
                headers=_auth(token),
                json={
                    "role": "teacher",
                    "account": "2026001",
                    "name": "重复教师",
                    "email": "duplicate@example.com",
                    "password": "another-pass",
                },
            )
            assert duplicate_staff.status_code == 409
            assert (
                duplicate_staff.json()["detail"]["error_code"]
                == "DUPLICATE_ACCOUNT"
            )

            # Same text in the student namespace is allowed when the school
            # differs.  Repeating it in the same school is a clear 409.
            class_b = repo.create_class(
                school="乙大学",
                grade="2026",
                major="软件",
                teacher_id=admin.id,
            )
            crossing = client.post(
                f"/classes/{class_b.id}/students",
                headers=_auth(token),
                json={
                    "studentId": "2026001",
                    "name": "跨校同名",
                    "email": "cross@example.com",
                    "password": "student-pass",
                },
            )
            assert crossing.status_code == 200, crossing.text
            same_school = client.post(
                f"/classes/{class_a.id}/students",
                headers=_auth(token),
                json={
                    "studentId": "2026001",
                    "name": "同校重复",
                    "email": "same-school@example.com",
                    "password": "student-pass",
                },
            )
            assert same_school.status_code == 409
            assert (
                same_school.json()["detail"]["error_code"]
                == "DUPLICATE_STUDENT_ID"
            )
    finally:
        repo.session.close()
        engine.dispose()


def test_cross_school_student_ids_and_transfer_constraints_are_atomic(
    tmp_path: Path,
) -> None:
    engine, repo = _repository(_url(tmp_path / "transfer.db"))
    try:
        admin, class_a, class_b = _seed_staff_and_classes(repo)
        with repo.transaction():
            student_a = repo.create_user(
                role="student",
                account="S100",
                name="甲学生",
                email="a@example.com",
                password="student-pass",
                student_id="S100",
                class_id=class_a.id,
            )
            student_b = repo.create_user(
                role="student",
                account="S100",
                name="乙学生",
                email="b@example.com",
                password="student-pass",
                student_id="S100",
                class_id=class_b.id,
            )
        key_a = repo.session.get(StudentSchoolKey, student_a.id)
        key_b = repo.session.get(StudentSchoolKey, student_b.id)
        assert key_a is not None and key_b is not None
        assert key_a.school_key == normalize_school_key("甲大学")
        assert key_b.school_key == normalize_school_key("乙大学")

        token = AuthService(repo).login("root", PASSWORD, NOW).token
        assert token is not None
        with _client(repo) as client:
            conflict = client.put(
                f"/students/{student_b.id}",
                headers=_auth(token),
                json={
                    "studentId": "S100",
                    "name": "乙学生",
                    "email": "b@example.com",
                    "password": "",
                    "classId": class_a.id,
                },
            )
            assert conflict.status_code == 409
            assert conflict.json()["detail"]["error_code"] == "DUPLICATE_STUDENT_ID"

            rename = client.put(
                f"/classes/{class_b.id}",
                headers=_auth(token),
                json={
                    "school": "甲大学",
                    "grade": "2026",
                    "major": "软件",
                    "logo": None,
                },
            )
            assert rename.status_code == 409
            assert rename.json()["detail"]["error_code"] == "DUPLICATE_STUDENT_ID"

        repo.session.refresh(student_b)
        assert student_b.class_id == class_b.id
        repo.session.refresh(class_b)
        key_b = repo.session.get(StudentSchoolKey, student_b.id)
        assert class_b.school == "乙大学"
        assert key_b is not None
        assert key_b.school_key == normalize_school_key("乙大学")

        with repo.transaction():
            class_c = repo.create_class(
                school="丙大学", grade="2026", major="人工智能", teacher_id=admin.id
            )
            repo.update_student(
                student_b.id,
                new_student_id="S100",
                name="乙学生",
                email="b@example.com",
                password=None,
                class_id=class_c.id,
            )
        repo.session.refresh(student_b)
        key_b = repo.session.get(StudentSchoolKey, student_b.id)
        assert student_b.class_id == class_c.id
        assert key_b is not None and key_b.school_key == normalize_school_key("丙大学")
    finally:
        repo.session.close()
        engine.dispose()


def test_concurrent_same_school_duplicate_is_rejected_by_database(
    tmp_path: Path,
) -> None:
    database_url = _url(tmp_path / "concurrent.db")
    engine, repo = _repository(database_url)
    try:
        _, class_a, _ = _seed_staff_and_classes(repo)
        class_id = class_a.id
    finally:
        repo.session.close()
        engine.dispose()

    barrier = Barrier(2)

    def create_same_student(index: int) -> str:
        local_engine = create_db_engine(database_url)
        session = create_session_factory(local_engine)()
        local_repo = Repository(session)
        barrier.wait()
        try:
            with local_repo.transaction():
                local_repo.create_user(
                    role="student",
                    account="RACE-1",
                    name=f"并发学生{index}",
                    email=f"race{index}@example.com",
                    password="student-pass",
                    student_id="RACE-1",
                    class_id=class_id,
                )
            return "saved"
        except DatabaseConstraintConflict as error:
            return error.error_code.value
        finally:
            session.close()
            local_engine.dispose()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(create_same_student, (1, 2)))
    assert sorted(results) == ["DUPLICATE_STUDENT_ID", "saved"]

    check_engine = create_db_engine(database_url)
    session = create_session_factory(check_engine)()
    assert len(Repository(session).list_students(class_id=class_id)) == 1
    session.close()
    check_engine.dispose()

    staff_barrier = Barrier(2)

    def create_same_staff(index: int) -> str:
        local_engine = create_db_engine(database_url)
        local_session = create_session_factory(local_engine)()
        local_repo = Repository(local_session)
        staff_barrier.wait()
        try:
            with local_repo.transaction():
                local_repo.create_user(
                    role="teacher",
                    account="STAFF-RACE",
                    name=f"并发教师{index}",
                    email=f"staff-race-{index}@example.com",
                    password="teacher-pass",
                )
            return "saved"
        except DatabaseConstraintConflict as error:
            return error.error_code.value
        finally:
            local_session.close()
            local_engine.dispose()

    with ThreadPoolExecutor(max_workers=2) as executor:
        staff_results = list(executor.map(create_same_staff, (1, 2)))
    assert sorted(staff_results) == ["DUPLICATE_ACCOUNT", "saved"]


def test_query_plans_use_identity_and_assignment_indexes(tmp_path: Path) -> None:
    engine, repo = _repository(_url(tmp_path / "plans.db"))
    try:
        plans = {}
        with engine.connect() as connection:
            plans["users"] = " ".join(
                str(row[-1])
                for row in connection.execute(
                    text(
                        "EXPLAIN QUERY PLAN "
                        "SELECT id FROM users WHERE class_id = :class_id "
                        "AND role = 'student' ORDER BY created_at, id"
                    ),
                    {"class_id": "class"},
                )
            )
            plans["classes"] = " ".join(
                str(row[-1])
                for row in connection.execute(
                    text(
                        "EXPLAIN QUERY PLAN "
                        "SELECT id FROM classes WHERE teacher_id = :teacher_id "
                        "ORDER BY created_at, id"
                    ),
                    {"teacher_id": "teacher"},
                )
            )
            plans["submissions"] = " ".join(
                str(row[-1])
                for row in connection.execute(
                    text(
                        "EXPLAIN QUERY PLAN "
                        "SELECT id FROM submissions WHERE assignment_id = :assignment_id "
                        "ORDER BY student_id"
                    ),
                    {"assignment_id": "assignment"},
                )
            )
        assert "ix_users_class_role" in plans["users"]
        assert "ix_classes_teacher_id" in plans["classes"]
        assert "ix_submissions_assignment_student" in plans["submissions"]
    finally:
        repo.session.close()
        engine.dispose()


def test_create_all_is_concurrent_and_never_upgrades_existing_database(
    tmp_path: Path,
) -> None:
    sentinel = tmp_path / "sentinel.db"
    connection = sqlite3.connect(sentinel)
    connection.execute("CREATE TABLE sentinel (id INTEGER PRIMARY KEY)")
    connection.commit()
    connection.close()
    engine = create_db_engine(_url(sentinel))
    try:
        create_all(engine)
        assert set(inspect(engine).get_table_names()) == {"sentinel"}
    finally:
        engine.dispose()

    database_url = _url(tmp_path / "concurrent-init.db")
    barrier = Barrier(6)

    def initialize(_index: int) -> None:
        local_engine = create_db_engine(database_url)
        barrier.wait()
        try:
            create_all(local_engine)
        finally:
            local_engine.dispose()

    with ThreadPoolExecutor(max_workers=6) as executor:
        list(executor.map(initialize, range(6)))
    check_engine = create_db_engine(database_url)
    try:
        tables = set(inspect(check_engine).get_table_names())
        assert {
            "users",
            "classes",
            "courses",
            "assignments",
            "submissions",
            "staff_account_keys",
            "student_school_keys",
        } <= tables
    finally:
        check_engine.dispose()


def test_explicit_upgrade_removes_legacy_global_uniques_without_data_loss(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "legacy.db"
    connection = sqlite3.connect(database_path)
    connection.executescript(
        """
        CREATE TABLE users (
          id VARCHAR(36) PRIMARY KEY,
          role VARCHAR(16) NOT NULL,
          account VARCHAR(64) NOT NULL,
          name VARCHAR(64),
          email VARCHAR(254),
          password VARCHAR(255),
          avatar TEXT,
          email_verified BOOLEAN NOT NULL DEFAULT 0,
          created_at DATETIME NOT NULL,
          student_id VARCHAR(64),
          class_id VARCHAR(36),
          UNIQUE(account),
          UNIQUE(student_id),
          FOREIGN KEY(class_id) REFERENCES classes(id)
        );
        CREATE TABLE classes (
          id VARCHAR(36) PRIMARY KEY,
          school VARCHAR(50) NOT NULL,
          grade VARCHAR(50) NOT NULL,
          major VARCHAR(50) NOT NULL,
          logo TEXT,
          teacher_id VARCHAR(36) NOT NULL,
          created_at DATETIME NOT NULL,
          FOREIGN KEY(teacher_id) REFERENCES users(id)
        );
        CREATE TABLE courses (
          id VARCHAR(36) PRIMARY KEY,
          semester VARCHAR(64) NOT NULL,
          name VARCHAR(50) NOT NULL,
          class_id VARCHAR(36) NOT NULL,
          teacher_id VARCHAR(36) NOT NULL,
          created_at DATETIME NOT NULL,
          FOREIGN KEY(class_id) REFERENCES classes(id),
          FOREIGN KEY(teacher_id) REFERENCES users(id)
        );
        CREATE TABLE assignments (
          id VARCHAR(36) PRIMARY KEY,
          title VARCHAR(100) NOT NULL,
          content TEXT NOT NULL,
          course_id VARCHAR(36) NOT NULL,
          allowed_extensions JSON NOT NULL,
          max_file_size_mb INTEGER NOT NULL,
          deadline DATETIME NOT NULL,
          created_at DATETIME NOT NULL,
          FOREIGN KEY(course_id) REFERENCES courses(id)
        );
        CREATE TABLE submissions (
          id VARCHAR(36) PRIMARY KEY,
          student_id VARCHAR(36) NOT NULL,
          assignment_id VARCHAR(36) NOT NULL,
          files JSON NOT NULL,
          comment TEXT NOT NULL,
          submitted_at DATETIME NOT NULL,
          UNIQUE(student_id, assignment_id),
          FOREIGN KEY(student_id) REFERENCES users(id),
          FOREIGN KEY(assignment_id) REFERENCES assignments(id)
        );
        INSERT INTO users
          VALUES ('t','teacher','T','教师','t@example.com','teacher-pass',NULL,1,
                  '2024-01-01 00:00:00',NULL,NULL);
        INSERT INTO classes
          VALUES ('a','甲大学','2026','计算机',NULL,'t','2024-01-01 00:00:00');
        INSERT INTO users
          VALUES ('s','student','S','学生','s@example.com','student-pass',NULL,1,
                  '2024-01-01 00:00:00','S','a');
        """
    )
    connection.commit()
    connection.close()

    database_url = _url(database_path)
    engine = create_db_engine(database_url)
    # Application startup must not add extension tables to this existing DB.
    create_all(engine)
    names_before = set(inspect(engine).get_table_names())
    assert "staff_account_keys" not in names_before
    assert "student_school_keys" not in names_before

    # The unmigrated legacy database remains usable for both login paths.
    session = create_session_factory(engine)()
    repo = Repository(session)
    try:
        assert not repo.identity_tables_available()
        assert AuthService(repo).login("T", "teacher-pass", NOW).ok
        assert AuthService(repo).login_student(
            "甲大学", "S", "student-pass", NOW
        ).ok
    finally:
        session.close()
        engine.dispose()

    first = upgrade_database(database_url)
    second = upgrade_database(database_url)
    assert first.staff_key_count == 1
    assert first.student_key_count == 1
    assert second == first

    engine = create_db_engine(database_url)
    try:
        assert inspect(engine).get_unique_constraints("users") == []
        with engine.connect() as connection:
            assert connection.execute(text("SELECT COUNT(*) FROM users")).scalar() == 2
            assert connection.execute(text("PRAGMA integrity_check")).scalar() == "ok"
            assert connection.execute(text("PRAGMA foreign_key_check")).fetchall() == []
        session = create_session_factory(engine)()
        repo = Repository(session)
        try:
            # Old global account/student_id UNIQUE constraints are gone: a
            # student number may now equal a staff account.
            with repo.transaction():
                repo.create_user(
                    role="teacher",
                    account="S",
                    name="同名教师",
                    email="same@example.com",
                    password="teacher-pass",
                )
            assert AuthService(repo).login("T", "teacher-pass", NOW).role == "teacher"
            assert (
                AuthService(repo)
                .login_student("甲大学", "S", "student-pass", NOW)
                .role
                == "student"
            )
        finally:
            session.close()
    finally:
        engine.dispose()


def test_upgrade_aborts_before_ddl_on_duplicate_source_identities(tmp_path: Path) -> None:
    database_path = tmp_path / "duplicate-legacy.db"
    connection = sqlite3.connect(database_path)
    connection.executescript(
        """
        CREATE TABLE users (
          id VARCHAR(36) PRIMARY KEY,
          role VARCHAR(16) NOT NULL,
          account VARCHAR(64) NOT NULL,
          name VARCHAR(64),
          email VARCHAR(254),
          password VARCHAR(255),
          avatar TEXT,
          email_verified BOOLEAN NOT NULL DEFAULT 0,
          created_at DATETIME NOT NULL,
          student_id VARCHAR(64),
          class_id VARCHAR(36)
        );
        CREATE TABLE classes (
          id VARCHAR(36) PRIMARY KEY,
          school VARCHAR(50) NOT NULL,
          grade VARCHAR(50) NOT NULL,
          major VARCHAR(50) NOT NULL,
          logo TEXT,
          teacher_id VARCHAR(36) NOT NULL,
          created_at DATETIME NOT NULL
        );
        CREATE TABLE courses (
          id VARCHAR(36) PRIMARY KEY,
          semester VARCHAR(64) NOT NULL,
          name VARCHAR(50) NOT NULL,
          class_id VARCHAR(36) NOT NULL,
          teacher_id VARCHAR(36) NOT NULL,
          created_at DATETIME NOT NULL
        );
        CREATE TABLE assignments (
          id VARCHAR(36) PRIMARY KEY,
          title VARCHAR(100) NOT NULL,
          content TEXT NOT NULL,
          course_id VARCHAR(36) NOT NULL,
          allowed_extensions JSON NOT NULL,
          max_file_size_mb INTEGER NOT NULL,
          deadline DATETIME NOT NULL,
          created_at DATETIME NOT NULL
        );
        CREATE TABLE submissions (
          id VARCHAR(36) PRIMARY KEY,
          student_id VARCHAR(36) NOT NULL,
          assignment_id VARCHAR(36) NOT NULL,
          files JSON NOT NULL,
          comment TEXT NOT NULL,
          submitted_at DATETIME NOT NULL
        );
        INSERT INTO users VALUES
          ('u1','teacher','DUP','一','a@example.com','p',NULL,1,
           '2024-01-01 00:00:00',NULL,NULL),
          ('u2','teacher','DUP','二','b@example.com','p',NULL,1,
           '2024-01-01 00:00:00',NULL,NULL);
        """
    )
    connection.commit()
    connection.close()

    database_url = _url(database_path)
    with pytest.raises(MigrationError, match="重复教职工账号"):
        upgrade_database(database_url)

    engine = create_db_engine(database_url)
    try:
        tables = set(inspect(engine).get_table_names())
        assert "staff_account_keys" not in tables
        with engine.connect() as connection:
            assert connection.execute(text("SELECT COUNT(*) FROM users")).scalar() == 2
    finally:
        engine.dispose()


def test_direct_module_cli_creates_and_upgrades_fresh_sqlite_in_isolated_processes(
    tmp_path: Path,
) -> None:
    backend_root = Path(__file__).resolve().parents[2]
    database_path = tmp_path / "direct-cli.db"
    database_url = _url(database_path)
    process_env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "PYTHONPATH": str(backend_root),
        "PYTHONDONTWRITEBYTECODE": "1",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }

    for _ in range(2):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "app.migrate_database",
                "upgrade",
                f"--database-url={database_url}",
            ],
            cwd=backend_root,
            env=process_env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert "upgrade completed:" in result.stdout

    engine = create_db_engine(database_url)
    try:
        tables = set(inspect(engine).get_table_names())
        assert {
            "users",
            "classes",
            "courses",
            "assignments",
            "submissions",
            "staff_account_keys",
            "student_school_keys",
        } <= tables
        with engine.connect() as connection:
            assert connection.execute(text("PRAGMA integrity_check")).scalar() == "ok"
            assert connection.execute(text("PRAGMA foreign_key_check")).fetchall() == []
    finally:
        engine.dispose()
