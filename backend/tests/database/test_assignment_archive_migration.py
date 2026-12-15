"""作业归档扩展表的显式迁移与首次启用状态回归。"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import inspect, text

from app.db import Base, create_all, create_db_engine
from app.migrate_database import upgrade_database
from app.models import (
    ArchiveCleanupItem,
    ArchiveDownloadToken,
    ArchiveWorkerState,
    AssignmentArchive,
)


def _url(path: Path) -> str:
    return f"sqlite+pysqlite:///{path}"


def test_existing_database_upgrade_adds_archive_schema_idempotently(
    tmp_path: Path,
) -> None:
    database = tmp_path / "existing.db"
    engine = create_db_engine(_url(database))
    try:
        Base.metadata.create_all(engine)
        with engine.begin() as connection:
            for table in (
                ArchiveCleanupItem.__tablename__,
                ArchiveDownloadToken.__tablename__,
                ArchiveWorkerState.__tablename__,
                AssignmentArchive.__tablename__,
            ):
                connection.exec_driver_sql(f"DROP TABLE {table}")
    finally:
        engine.dispose()

    # Startup must not migrate an existing business database.
    engine = create_db_engine(_url(database))
    try:
        create_all(engine)
        assert AssignmentArchive.__tablename__ not in inspect(engine).get_table_names()
    finally:
        engine.dispose()

    first = upgrade_database(_url(database))
    second = upgrade_database(_url(database))
    assert first == second

    engine = create_db_engine(_url(database))
    try:
        inspector = inspect(engine)
        assert {
            AssignmentArchive.__tablename__,
            ArchiveCleanupItem.__tablename__,
            ArchiveDownloadToken.__tablename__,
            ArchiveWorkerState.__tablename__,
        } <= set(inspector.get_table_names())

        columns = {
            item["name"]: item
            for item in inspector.get_columns(AssignmentArchive.__tablename__)
        }
        assert {
            "id",
            "assignment_id",
            "course_id",
            "teacher_id",
            "status",
            "progress",
            "assignment_title",
            "course_name",
            "teacher_name",
            "storage_id",
            "filename",
            "sha256",
            "archive_size",
            "original_size",
            "file_count",
            "archived_at",
            "teacher_expires_at",
            "cleanup_status",
            "reminder_sent_at",
            "error_message",
            "deleted_at",
            "deleted_by",
            "snapshot_json",
            "created_at",
            "updated_at",
        } <= set(columns)
        assert columns["archived_at"]["nullable"] is True

        unique_constraints = inspector.get_unique_constraints(
            AssignmentArchive.__tablename__
        )
        assert any(
            item["column_names"] == ["assignment_id"]
            for item in unique_constraints
        )

        token_columns = {
            item["name"]
            for item in inspector.get_columns(ArchiveDownloadToken.__tablename__)
        }
        assert {
            "token_hash",
            "archive_id",
            "owner_id",
            "session_id",
            "created_at",
            "expires_at",
            "used_at",
        } <= token_columns
        with engine.connect() as connection:
            assert connection.execute(text("PRAGMA foreign_key_check")).fetchall() == []
    finally:
        engine.dispose()


def test_empty_database_creates_all_archive_tables_once(tmp_path: Path) -> None:
    database = tmp_path / "empty.db"
    report = upgrade_database(_url(database))
    assert report.index_count >= sum(
        len(table.indexes)
        for table in (
            AssignmentArchive.__table__,
            ArchiveCleanupItem.__table__,
            ArchiveDownloadToken.__table__,
            ArchiveWorkerState.__table__,
        )
    )
    engine = create_db_engine(_url(database))
    try:
        tables = set(inspect(engine).get_table_names())
        assert AssignmentArchive.__tablename__ in tables
        assert ArchiveWorkerState.__tablename__ in tables
    finally:
        engine.dispose()


def test_offline_snapshot_helpers_copy_durable_archive_state_only(tmp_path: Path) -> None:
    from sqlalchemy import select

    from app.db import create_session_factory
    from app.migrate_database import (
        _insert_archive_snapshot,
        _insert_core_snapshot,
        _populate_target_keys,
        _source_preflight,
    )
    from app.models import Assignment, ArchiveWorkerState
    from app.repository import Repository

    source = create_db_engine(_url(tmp_path / "source.db"))
    create_all(source)
    session = create_session_factory(source)()
    repo = Repository(session)
    try:
        with repo.transaction():
            teacher = repo.create_user(
                role="teacher", account="copy-teacher", name="教师", password="hash"
            )
            clazz = repo.create_class(
                school="迁移大学", grade="2026", major="软件", teacher_id=teacher.id
            )
            course = repo.create_course(
                semester="2026", name="迁移课程", class_id=clazz.id, teacher_id=teacher.id
            )
            assignment = repo.create_assignment(
                title="迁移归档", course_id=course.id, allowed_extensions=[".pdf"],
                deadline=__import__("datetime").datetime(2026, 1, 1),
            )
            archive = repo.create_archive(
                assignment=assignment,
                course=course,
                snapshot_json="{}",
                created_at=__import__("datetime").datetime(2026, 1, 2),
            )
            archive.status = "ready"
            archive.archived_at = __import__("datetime").datetime(2026, 1, 2)
            session.add(
                ArchiveWorkerState(
                    id=1,
                    first_enabled_at=__import__("datetime").datetime(2026, 1, 1),
                    builder_owner="stale-worker",
                    builder_lease_expires_at=__import__("datetime").datetime(2026, 1, 3),
                    created_at=__import__("datetime").datetime(2026, 1, 1),
                    updated_at=__import__("datetime").datetime(2026, 1, 1),
                )
            )
    finally:
        session.close()

    snapshot, source_counts = _source_preflight(source)
    assert source_counts["assignments"] == 1
    assert len(snapshot["assignment_archives"]) == 1
    assert len(snapshot["assignment_archive_state"]) == 1

    target = create_db_engine(_url(tmp_path / "target.db"))
    create_all(target)
    with target.begin() as connection:
        _insert_core_snapshot(connection, snapshot)
        _insert_archive_snapshot(connection, snapshot)
        _populate_target_keys(connection)
    with target.connect() as connection:
        assert connection.execute(
            select(AssignmentArchive).where(AssignmentArchive.status == "ready")
        ).first() is not None
        state = connection.execute(select(ArchiveWorkerState)).mappings().one()
        assert state["first_enabled_at"] is not None
        assert state["builder_owner"] is None
        assert state["builder_lease_expires_at"] is None
        assert connection.execute(
            select(Assignment).where(Assignment.title == "迁移归档")
        ).first() is not None

    source.dispose()
    target.dispose()
