"""PostgreSQL integration tests for explicit migration and identities.

These tests require ``TEST_POSTGRES_ADMIN_URL`` pointing at a disposable
PostgreSQL instance controlled by the test operator.  Each test creates and
drops its own uniquely named database; it never mutates an existing database.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Barrier
from typing import Iterator

import pytest
from sqlalchemy import inspect, make_url, text
from sqlalchemy.engine import URL

from app.db import create_all, create_db_engine, create_session_factory
from app.db_constraints import DatabaseConstraintConflict
from app.migrate_database import (
    MigrationError,
    copy_sqlite_to_postgres,
)
from app.repository import Repository
from app.services.password_service import hash_password

psycopg = pytest.importorskip("psycopg")
from psycopg import sql  # noqa: E402

SQL = sql.SQL
Identifier = sql.Identifier

NOW = datetime(2024, 1, 1, 12)
PASSWORD = "postgres-test-pass"


def _target_url(admin_url: URL, database: str) -> str:
    return admin_url.set(
        drivername="postgresql+psycopg", database=database
    ).render_as_string(hide_password=False)


@pytest.fixture()
def postgres_database() -> Iterator[str]:
    admin_raw = os.getenv("TEST_POSTGRES_ADMIN_URL", "").strip()
    if not admin_raw:
        pytest.skip("TEST_POSTGRES_ADMIN_URL is not configured")
    admin_url = make_url(admin_raw)
    psycopg_url = admin_url.set(drivername="postgresql")
    database = f"fus_test_{uuid.uuid4().hex[:12]}"
    admin = psycopg.connect(
        psycopg_url.render_as_string(hide_password=False),
        autocommit=True,
    )
    try:
        admin.execute(
            SQL("CREATE DATABASE {}").format(Identifier(database))
        )
        yield _target_url(admin_url, database)
    finally:
        admin.execute(
            SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                Identifier(database)
            )
        )
        admin.close()


def _seed_sqlite_source(path: Path) -> str:
    url = f"sqlite+pysqlite:///{path}"
    engine = create_db_engine(url)
    create_all(engine)
    session = create_session_factory(engine)()
    repo = Repository(session)
    try:
        with repo.transaction():
            teacher = repo.create_user(
                role="teacher",
                account="T",
                name="教师",
                email="teacher@example.com",
                password=hash_password(PASSWORD),
            )
            class_a = repo.create_class(
                school="甲大学", grade="2026", major="计算机", teacher_id=teacher.id
            )
            class_b = repo.create_class(
                school="乙大学", grade="2026", major="软件", teacher_id=teacher.id
            )
            course = repo.create_course(
                semester="2026秋",
                name="数据库",
                class_id=class_a.id,
                teacher_id=teacher.id,
            )
            assignment = repo.create_assignment(
                title="迁移作业",
                course_id=course.id,
                allowed_extensions=[".pdf"],
                deadline=datetime(2025, 1, 1),
            )
            student_a = repo.create_user(
                role="student",
                account="S",
                name="甲学生",
                email="a@example.com",
                password=hash_password(PASSWORD),
                student_id="S",
                class_id=class_a.id,
            )
            repo.create_user(
                role="student",
                account="S",
                name="乙学生",
                email="b@example.com",
                password=hash_password(PASSWORD),
                student_id="S",
                class_id=class_b.id,
            )
            repo.create_submission(
                student_id=student_a.id,
                assignment_id=assignment.id,
                files=[{"name": "answer.pdf", "size": 7, "storageId": "storage-1"}],
                comment="迁移备注",
                submitted_at=datetime(2024, 12, 31),
            )
        # Ephemeral authentication/session state is intentionally not part of
        # the business migration boundary.
        session.execute(
            text(
                "CREATE TABLE ext_auth_sessions "
                "(id VARCHAR(64) PRIMARY KEY, user_id VARCHAR(36))"
            )
        )
        session.commit()
    finally:
        session.close()
        engine.dispose()
    return url


def test_copy_preserves_rows_cycles_keys_and_skips_ephemeral_auth_state(
    tmp_path: Path, postgres_database: str
) -> None:
    source_url = _seed_sqlite_source(tmp_path / "offline-copy.db")
    report = copy_sqlite_to_postgres(source_url, postgres_database)
    assert report.source_counts == {
        "users": 3,
        "classes": 2,
        "courses": 1,
        "assignments": 1,
        "submissions": 1,
    }
    assert report.target_counts == report.source_counts
    assert report.staff_key_count == 1
    assert report.student_key_count == 2

    engine = create_db_engine(postgres_database)
    try:
        tables = set(inspect(engine).get_table_names(schema="public"))
        assert {
            "users",
            "classes",
            "courses",
            "assignments",
            "submissions",
            "staff_account_keys",
            "student_school_keys",
        } <= tables
        assert "ext_auth_sessions" not in tables

        with engine.connect() as connection:
            assert connection.execute(
                text(
                    "SELECT count(*) FROM student_school_keys "
                    "WHERE school_key IN "
                    "(SELECT school_key FROM student_school_keys GROUP BY school_key)"
                )
            ).scalar() == 2
            index_names = set(
                connection.execute(
                    text(
                        "SELECT indexname FROM pg_indexes "
                        "WHERE schemaname='public'"
                    )
                ).scalars()
            )
        assert {
            "ix_users_class_role",
            "ix_classes_teacher_id",
            "ix_submissions_assignment_student",
        } <= index_names

        session = create_session_factory(engine)()
        repo = Repository(session)
        try:
            with pytest.raises(DatabaseConstraintConflict) as duplicate:
                with repo.transaction():
                    repo.create_user(
                        role="teacher",
                        account="T",
                        name="重复",
                        email="duplicate@example.com",
                        password=hash_password(PASSWORD),
                    )
            assert duplicate.value.error_code.value == "DUPLICATE_ACCOUNT"
        finally:
            session.close()

        with pytest.raises(MigrationError, match="非空"):
            copy_sqlite_to_postgres(source_url, postgres_database)
    finally:
        engine.dispose()


def test_target_is_empty_after_copy_validation_failure(
    tmp_path: Path, postgres_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_url = _seed_sqlite_source(tmp_path / "rollback-source.db")
    import app.migrate_database as migration

    def fail_validation(*_args, **_kwargs):
        raise MigrationError("刻意注入的迁移后校验失败")

    monkeypatch.setattr(migration, "_validate_copy", fail_validation)
    with pytest.raises(MigrationError, match="刻意注入"):
        migration.copy_sqlite_to_postgres(source_url, postgres_database)

    engine = create_db_engine(postgres_database)
    try:
        assert inspect(engine).get_table_names(schema="public") == []
    finally:
        engine.dispose()


def test_postgres_concurrent_startup_and_duplicate_identity_are_safe(
    postgres_database: str,
) -> None:
    barrier = Barrier(4)

    def initialize(_index: int) -> None:
        engine = create_db_engine(postgres_database)
        barrier.wait()
        try:
            create_all(engine)
        finally:
            engine.dispose()

    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(initialize, range(4)))

    engine = create_db_engine(postgres_database)
    session = create_session_factory(engine)()
    repo = Repository(session)
    try:
        with repo.transaction():
            teacher = repo.create_user(
                role="teacher",
                account="root",
                name="教师",
                email="root@example.com",
                password=hash_password(PASSWORD),
            )
            class_a = repo.create_class(
                school="并发大学", grade="2026", major="计算机", teacher_id=teacher.id
            )
        class_id = class_a.id
    finally:
        session.close()
        engine.dispose()

    insert_barrier = Barrier(2)

    def create_duplicate(index: int) -> str:
        local_engine = create_db_engine(postgres_database)
        local_session = create_session_factory(local_engine)()
        local_repo = Repository(local_session)
        insert_barrier.wait()
        try:
            with local_repo.transaction():
                local_repo.create_user(
                    role="student",
                    account="PG-RACE",
                    name=f"并发{index}",
                    email=f"pg-race-{index}@example.com",
                    password=hash_password(PASSWORD),
                    student_id="PG-RACE",
                    class_id=class_id,
                )
            return "saved"
        except DatabaseConstraintConflict as error:
            return error.error_code.value
        finally:
            local_session.close()
            local_engine.dispose()

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(create_duplicate, (1, 2)))
    assert sorted(outcomes) == ["DUPLICATE_STUDENT_ID", "saved"]

    check_engine = create_db_engine(postgres_database)
    try:
        session = create_session_factory(check_engine)()
        try:
            assert len(Repository(session).list_students(class_id=class_id)) == 1
        finally:
            session.close()
    finally:
        check_engine.dispose()


def test_postgres_upgrade_drops_legacy_global_uniques_and_is_idempotent(
    postgres_database: str,
) -> None:
    from app.migrate_database import upgrade_database

    engine = create_db_engine(postgres_database)
    create_all(engine)
    session = create_session_factory(engine)()
    repo = Repository(session)
    try:
        with repo.transaction():
            teacher = repo.create_user(
                role="teacher",
                account="T",
                name="教师",
                email="teacher@example.com",
                password=hash_password(PASSWORD),
            )
            class_a = repo.create_class(
                school="升级大学", grade="2026", major="计算机", teacher_id=teacher.id
            )
            repo.create_user(
                role="student",
                account="S",
                name="学生",
                email="student@example.com",
                password=hash_password(PASSWORD),
                student_id="S",
                class_id=class_a.id,
            )
        session.execute(
            text("ALTER TABLE users ADD CONSTRAINT legacy_account UNIQUE (account)")
        )
        session.execute(
            text("ALTER TABLE users ADD CONSTRAINT legacy_student UNIQUE (student_id)")
        )
        session.commit()
    finally:
        session.close()
        engine.dispose()

    first = upgrade_database(postgres_database)
    second = upgrade_database(postgres_database)
    assert first == second

    engine = create_db_engine(postgres_database)
    try:
        with engine.connect() as connection:
            constraints = set(
                connection.execute(
                    text(
                        "SELECT conname FROM pg_constraint "
                        "WHERE conrelid = 'users'::regclass"
                    )
                ).scalars()
            )
        assert "legacy_account" not in constraints
        assert "legacy_student" not in constraints

        session = create_session_factory(engine)()
        repo = Repository(session)
        try:
            with repo.transaction():
                repo.create_user(
                    role="teacher",
                    account="S",
                    name="同名教师",
                    email="same@example.com",
                    password=hash_password(PASSWORD),
                )
        finally:
            session.close()
    finally:
        engine.dispose()


def test_direct_module_cli_creates_and_reruns_on_temporary_postgres(
    tmp_path: Path, postgres_database: str
) -> None:
    backend_root = Path(__file__).resolve().parents[2]
    process_env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "PYTHONPATH": str(backend_root),
        "PYTHONDONTWRITEBYTECODE": "1",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }

    outputs: list[str] = []
    for _ in range(2):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "app.migrate_database",
                "upgrade",
                f"--database-url={postgres_database}",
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
        outputs.append(result.stdout.strip())
    assert outputs[0] == outputs[1]

    engine = create_db_engine(postgres_database)
    try:
        tables = set(inspect(engine).get_table_names(schema="public"))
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
            unvalidated = connection.execute(
                text(
                    "SELECT count(*) FROM pg_constraint "
                    "WHERE contype='f' AND NOT convalidated"
                )
            ).scalar()
            assert unvalidated == 0
    finally:
        engine.dispose()
