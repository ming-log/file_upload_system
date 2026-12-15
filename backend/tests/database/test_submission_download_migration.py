"""短时附件下载凭据表的显式迁移回归。"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import inspect, text

from app.db import Base, create_db_engine
from app.migrate_database import upgrade_database
from app.models import SubmissionDownloadToken


def _url(path: Path) -> str:
    return f"sqlite+pysqlite:///{path}"


def test_empty_and_existing_sqlite_upgrade_creates_download_token_table_once(
    tmp_path: Path,
) -> None:
    existing = tmp_path / "existing.db"
    engine = create_db_engine(_url(existing))
    try:
        Base.metadata.create_all(engine)
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP TABLE submission_download_tokens")
    finally:
        engine.dispose()

    # Startup create_all must never modify an existing business database.
    engine = create_db_engine(_url(existing))
    try:
        from app.db import create_all

        create_all(engine)
        assert "submission_download_tokens" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()

    first = upgrade_database(_url(existing))
    second = upgrade_database(_url(existing))
    assert second == first

    engine = create_db_engine(_url(existing))
    try:
        inspector = inspect(engine)
        assert SubmissionDownloadToken.__tablename__ in inspector.get_table_names()
        columns = {
            item["name"]: item
            for item in inspector.get_columns(SubmissionDownloadToken.__tablename__)
        }
        assert {
            "token_hash",
            "owner_id",
            "session_id",
            "auth_snapshot",
            "submission_id",
            "storage_id",
            "created_at",
            "expires_at",
            "used_at",
        } <= set(columns)
        assert columns["token_hash"]["primary_key"] == 1
        indexes = inspector.get_indexes(SubmissionDownloadToken.__tablename__)
        assert any(
            item["name"] == "ix_submission_download_tokens_expires_at"
            and item["column_names"] == ["expires_at"]
            for item in indexes
        )
        with engine.connect() as connection:
            assert connection.execute(text("PRAGMA foreign_key_check")).fetchall() == []
    finally:
        engine.dispose()


def test_upgrade_on_empty_sqlite_creates_all_download_tables(tmp_path: Path) -> None:
    database = tmp_path / "empty.db"
    report = upgrade_database(_url(database))
    assert report.index_count >= len(SubmissionDownloadToken.__table__.indexes)
    engine = create_db_engine(_url(database))
    try:
        assert SubmissionDownloadToken.__tablename__ in inspect(engine).get_table_names()
    finally:
        engine.dispose()
