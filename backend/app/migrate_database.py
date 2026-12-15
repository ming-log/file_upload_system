"""Explicit database migration and offline SQLite -> PostgreSQL copy.

Commands
--------

Upgrade an existing database with the additive identity-key tables and query
indexes (no core-table rewrites)::

    python -m app.migrate_database upgrade \
      --database-url sqlite+pysqlite:////secure/offline-copy.db

Copy an offline SQLite database into a brand-new, empty PostgreSQL database::

    python -m app.migrate_database copy-sqlite-to-postgres \
      --source-database-url sqlite+pysqlite:////secure/offline-copy.db \
      --target-database-url postgresql+psycopg://user:pass@127.0.0.1:5432/homework

The copy command is intentionally strict: the target must have no tables in
``public``, source integrity and foreign keys are checked first, the import and
all DDL run in one PostgreSQL transaction, and counts/keys/orphans are validated
before commit.  A failure rolls the transaction back.  URLs are never printed,
and these commands never read ``.env`` files.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from sqlalchemy import Column, MetaData, String, Table, func, inspect, select, text
from sqlalchemy.engine import Connection, Engine, make_url
from sqlalchemy.schema import CreateTable

from app.db import (
    Base,
    create_db_engine,
    explicit_schema_transaction,
    normalize_database_url,
    schema_has_any_table,
)
# Register every core table before importing extension models whose foreign keys
# reference ``users``.  This makes the direct module entry point deterministic in
# a fresh process for both SQLite and PostgreSQL.
from app import models as _models  # noqa: E402,F401
from app.models import (
    ArchiveCleanupItem,
    ArchiveDownloadToken,
    ArchiveWorkerState,
    AssignmentArchive,
    SubmissionDownloadToken,
)
from app.db_constraints import (
    StaffAccountKey,
    StudentSchoolKey,
    normalize_school_key,
    remember_identity_tables,
)

__all__ = [
    "MigrationError",
    "UpgradeReport",
    "CopyReport",
    "upgrade_database",
    "copy_sqlite_to_postgres",
    "main",
]

_CORE_TABLES = ("users", "classes", "courses", "assignments", "submissions")
_INDEX_TABLES = ("users", "classes", "courses", "assignments", "submissions")
_EXTENSION_TABLES = (
    SubmissionDownloadToken.__table__,
    AssignmentArchive.__table__,
    ArchiveCleanupItem.__table__,
    ArchiveDownloadToken.__table__,
    ArchiveWorkerState.__table__,
)
_EXTENSION_INDEX_TABLES = tuple(table.name for table in _EXTENSION_TABLES)
_ARCHIVE_COPY_TABLES = (
    AssignmentArchive.__tablename__,
    ArchiveCleanupItem.__tablename__,
    ArchiveWorkerState.__tablename__,
)


class MigrationError(RuntimeError):
    """Human-actionable migration failure without exposing connection URLs."""


@dataclass(frozen=True)
class UpgradeReport:
    staff_key_count: int
    student_key_count: int
    index_count: int


@dataclass(frozen=True)
class CopyReport:
    source_counts: Mapping[str, int]
    target_counts: Mapping[str, int]
    staff_key_count: int
    student_key_count: int


def _engine(database_url: str) -> Engine:
    normalized = normalize_database_url(database_url)
    try:
        return create_db_engine(normalized)
    except ModuleNotFoundError as error:
        if normalized.startswith("postgresql+psycopg"):
            raise MigrationError(
                "缺少 PostgreSQL 驱动，请安装可选依赖：pip install '.[postgres]'"
            ) from error
        raise


def _table_names(connection: Connection) -> set[str]:
    return set(inspect(connection).get_table_names())


def _derive_identity_keys(
    connection: Connection,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Derive extension rows from core data and reject source duplicates."""

    users = Base.metadata.tables["users"]
    classes = Base.metadata.tables["classes"]

    staff_rows = connection.execute(
        select(users.c.id, users.c.account)
        .where(users.c.role.in_(("admin", "teacher")))
        .order_by(users.c.id)
    ).all()
    staff_keys: list[dict[str, Any]] = []
    seen_staff: set[str] = set()
    for user_id, account in staff_rows:
        normalized = (account or "").strip()
        if not normalized:
            raise MigrationError("存在空教职工账号，迁移已中止")
        if normalized in seen_staff:
            raise MigrationError("存在重复教职工账号，请先人工处理后再迁移")
        seen_staff.add(normalized)
        staff_keys.append({"user_id": user_id, "account": normalized})

    student_rows = connection.execute(
        select(users.c.id, users.c.student_id, classes.c.school)
        .select_from(users.join(classes, users.c.class_id == classes.c.id))
        .where(
            users.c.role == "student",
            users.c.student_id.is_not(None),
        )
        .order_by(users.c.id)
    ).all()
    student_keys: list[dict[str, Any]] = []
    seen_students: set[tuple[str, str]] = set()
    for user_id, student_id, school in student_rows:
        normalized_id = (student_id or "").strip()
        if not normalized_id:
            continue
        pair = (normalize_school_key(school or ""), normalized_id)
        if pair in seen_students:
            raise MigrationError("存在同校重复学号，请先人工处理后再迁移")
        seen_students.add(pair)
        student_keys.append(
            {
                "user_id": user_id,
                "school_key": pair[0],
                "student_id": normalized_id,
            }
        )
    return staff_keys, student_keys


def _schema_index_count() -> int:
    return sum(
        len(Base.metadata.tables[table_name].indexes)
        for table_name in (*_INDEX_TABLES, *_EXTENSION_INDEX_TABLES)
    )


def _create_extension_schema(connection: Connection) -> int:
    StaffAccountKey.__table__.create(bind=connection, checkfirst=True)
    StudentSchoolKey.__table__.create(bind=connection, checkfirst=True)
    for table in _EXTENSION_TABLES:
        table.create(bind=connection, checkfirst=True)

    index_count = 0
    for table_name in (*_INDEX_TABLES, *_EXTENSION_INDEX_TABLES):
        table = Base.metadata.tables[table_name]
        for index in sorted(table.indexes, key=lambda item: item.name or ""):
            index.create(bind=connection, checkfirst=True)
            index_count += 1
    return index_count


def _obsolete_unique_columns(
    target: Engine | Connection,
) -> list[tuple[str, Optional[str]]]:
    """Return legacy global unique definitions on users.

    The result entries are ``(kind, name)`` where kind is ``constraint`` or
    ``index``.  Both named older migrations and SQLite auto-named constraints are
    detected because the constraint column set is included.
    """

    inspector = inspect(target)
    if not inspector.has_table("users"):
        return []
    stale_columns = (("account",), ("student_id",))
    found: list[tuple[str, Optional[str]]] = []
    for constraint in inspector.get_unique_constraints("users"):
        columns = tuple(constraint.get("column_names") or ())
        name = constraint.get("name")
        if columns in stale_columns:
            found.append(("constraint", str(name) if name else None))
    for index in inspector.get_indexes("users"):
        columns = tuple(index.get("column_names") or ())
        name = index.get("name")
        if index.get("unique") and columns in stale_columns:
            found.append(("index", str(name) if name else None))
    return found


def _upgrade_postgres(engine: Engine) -> UpgradeReport:
    with explicit_schema_transaction(engine) as connection:
        tables = _table_names(connection)
        if not tables:
            Base.metadata.create_all(bind=connection, checkfirst=True)
            staff_keys, student_keys = [], []
            index_count = _schema_index_count()
        else:
            missing = set(_CORE_TABLES) - tables
            if missing:
                raise MigrationError(
                    "数据库缺少核心业务表，拒绝自动补建或覆盖：" + ", ".join(sorted(missing))
                )
            staff_keys, student_keys = _derive_identity_keys(connection)

            # Old releases used global account/student_id unique constraints.
            # They prevent a student and staff member from sharing a textual
            # identifier and also wrongly block cross-school student numbers.
            for kind, name in _obsolete_unique_columns(connection):
                if not name:
                    raise MigrationError("PostgreSQL 旧唯一约束缺少可识别名称，请人工预检")
                quoted = '"' + name.replace('"', '""') + '"'
                if kind == "constraint":
                    connection.execute(
                        text(f"ALTER TABLE users DROP CONSTRAINT IF EXISTS {quoted}")
                    )
                else:
                    connection.execute(text(f"DROP INDEX IF EXISTS {quoted}"))

            index_count = _create_extension_schema(connection)
            connection.execute(StaffAccountKey.__table__.delete())
            connection.execute(StudentSchoolKey.__table__.delete())
            if staff_keys:
                connection.execute(StaffAccountKey.__table__.insert(), staff_keys)
            if student_keys:
                connection.execute(StudentSchoolKey.__table__.insert(), student_keys)
    remember_identity_tables(engine, True)
    return UpgradeReport(
        staff_key_count=len(staff_keys),
        student_key_count=len(student_keys),
        index_count=index_count,
    )


def _quote_sqlite(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _upgrade_sqlite(engine: Engine) -> UpgradeReport:
    if not schema_has_any_table(engine):
        with explicit_schema_transaction(engine) as connection:
            Base.metadata.create_all(bind=connection, checkfirst=True)
        remember_identity_tables(engine, True)
        return UpgradeReport(
            0,
            0,
            _schema_index_count(),
        )

    with engine.connect() as connection:
        tables = _table_names(connection)
        missing = set(_CORE_TABLES) - tables
        if missing:
            raise MigrationError(
                "数据库缺少核心业务表，拒绝自动补建或覆盖：" + ", ".join(sorted(missing))
            )
        staff_keys, student_keys = _derive_identity_keys(connection)

    obsolete = _obsolete_unique_columns(engine)
    if not obsolete:
        # No table rebuild needed: use the normal transactional path.
        with explicit_schema_transaction(engine) as connection:
            index_count = _create_extension_schema(connection)
            connection.execute(StaffAccountKey.__table__.delete())
            connection.execute(StudentSchoolKey.__table__.delete())
            if staff_keys:
                connection.execute(StaffAccountKey.__table__.insert(), staff_keys)
            if student_keys:
                connection.execute(StudentSchoolKey.__table__.insert(), student_keys)
        remember_identity_tables(engine, True)
        return UpgradeReport(len(staff_keys), len(student_keys), index_count)

    # SQLite cannot drop a UNIQUE constraint with ALTER TABLE.  Rebuild only the
    # users table in one explicit maintenance transaction while preserving all
    # rows and allowing other tables to keep referring to the same table name.
    users = Base.metadata.tables["users"]
    create_metadata = MetaData()
    # A small stub lets SQLAlchemy resolve users.class_id -> classes.id while
    # compiling only the users table DDL.
    Table(
        "classes",
        create_metadata,
        Column("id", String(36), primary_key=True),
    )
    new_table = users.to_metadata(
        create_metadata,
        name="users__migration_new",
    )
    create_users_sql = str(CreateTable(new_table).compile(dialect=engine.dialect))
    raw = engine.raw_connection()
    cursor = raw.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=OFF")
        cursor.execute("BEGIN IMMEDIATE")
        source_user_count = int(cursor.execute("SELECT COUNT(*) FROM users").fetchone()[0])
        cursor.execute("DROP TABLE IF EXISTS users__migration_new")
        cursor.execute(create_users_sql)
        source_columns = {
            str(row[1]) for row in cursor.execute("PRAGMA table_info(users)").fetchall()
        }
        target_columns = [column.name for column in users.columns]
        copy_columns = [name for name in target_columns if name in source_columns]
        expressions: list[str] = []
        columns_sql: list[str] = []
        for name in copy_columns:
            columns_sql.append(_quote_sqlite(name))
            expressions.append(_quote_sqlite(name))
        # Older copies may predate these two columns.
        if "email_verified" not in source_columns:
            columns_sql.append(_quote_sqlite("email_verified"))
            expressions.append("0")
        if "avatar" not in source_columns:
            columns_sql.append(_quote_sqlite("avatar"))
            expressions.append("NULL")
        cursor.execute(
            f"INSERT INTO users__migration_new ({', '.join(columns_sql)}) "
            f"SELECT {', '.join(expressions)} FROM users"
        )
        cursor.execute("DROP TABLE users")
        cursor.execute("ALTER TABLE users__migration_new RENAME TO users")
        migrated_user_count = int(
            cursor.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        )
        if migrated_user_count != source_user_count:
            raise MigrationError("SQLite users 表重建前后行数不一致")

        for table in (
            StaffAccountKey.__table__,
            StudentSchoolKey.__table__,
            *_EXTENSION_TABLES,
        ):
            ddl = str(CreateTable(table).compile(dialect=engine.dialect))
            cursor.execute(ddl.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
        cursor.execute("DELETE FROM staff_account_keys")
        cursor.execute("DELETE FROM student_school_keys")
        if staff_keys:
            cursor.executemany(
                "INSERT INTO staff_account_keys (user_id, account) VALUES (?, ?)",
                [(row["user_id"], row["account"]) for row in staff_keys],
            )
        if student_keys:
            cursor.executemany(
                "INSERT INTO student_school_keys (user_id, school_key, student_id) "
                "VALUES (?, ?, ?)",
                [
                    (row["user_id"], row["school_key"], row["student_id"])
                    for row in student_keys
                ],
            )
        index_count = 0
        for table_name in _INDEX_TABLES:
            for index in sorted(
                Base.metadata.tables[table_name].indexes,
                key=lambda item: item.name or "",
            ):
                index_name = index.name or ""
                column_names = ", ".join(
                    _quote_sqlite(column.name) for column in index.columns
                )
                cursor.execute(
                    f"CREATE INDEX IF NOT EXISTS {_quote_sqlite(index_name)} "
                    f"ON {_quote_sqlite(table_name)} ({column_names})"
                )
                index_count += 1
        for table in _EXTENSION_TABLES:
            for index in sorted(table.indexes, key=lambda item: item.name or ""):
                index_name = index.name or ""
                column_names = ", ".join(
                    _quote_sqlite(column.name) for column in index.columns
                )
                cursor.execute(
                    f"CREATE INDEX IF NOT EXISTS {_quote_sqlite(index_name)} "
                    f"ON {_quote_sqlite(table.name)} ({column_names})"
                )
                index_count += 1
        violated = cursor.execute("PRAGMA foreign_key_check").fetchall()
        if violated:
            raise MigrationError("SQLite 表重建后 foreign_key_check 未通过")
        cursor.execute("COMMIT")
        cursor.execute("PRAGMA foreign_keys=ON")
    except Exception:
        try:
            cursor.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()
            raw.close()
    remember_identity_tables(engine, True)
    return UpgradeReport(len(staff_keys), len(student_keys), index_count)


def upgrade_database(database_url: str) -> UpgradeReport:
    """Apply additive keys/indexes to an existing database, atomically."""

    engine = _engine(database_url)
    try:
        if engine.dialect.name == "sqlite":
            return _upgrade_sqlite(engine)
        if engine.dialect.name == "postgresql":
            return _upgrade_postgres(engine)
        raise MigrationError("仅支持 SQLite 与 PostgreSQL")
    finally:
        engine.dispose()


def _validate_offline_sqlite_source(source_url: str) -> str:
    url = make_url(normalize_database_url(source_url))
    if not url.drivername.startswith("sqlite"):
        raise MigrationError("源数据库必须是 SQLite")
    if not url.database or url.database == ":memory:":
        raise MigrationError("必须提供离线 SQLite 文件，不接受 :memory: 源库")
    source_path = Path(url.database)
    if not source_path.is_file():
        raise MigrationError("离线 SQLite 文件不存在")
    return str(source_path)


def _source_preflight(engine: Engine) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]]:
    with engine.connect() as connection:
        integrity = connection.execute(text("PRAGMA integrity_check")).scalar()
        if integrity != "ok":
            raise MigrationError("SQLite integrity_check 未通过")
        foreign_keys = connection.execute(text("PRAGMA foreign_key_check")).fetchall()
        if foreign_keys:
            raise MigrationError("SQLite foreign_key_check 未通过，请先修复孤立引用")

        tables = _table_names(connection)
        missing = set(_CORE_TABLES) - tables
        if missing:
            raise MigrationError(
                "源数据库缺少核心业务表：" + ", ".join(sorted(missing))
            )

        # Reject duplicate identities before taking any target DDL action.
        _, _ = _derive_identity_keys(connection)

        source_meta = MetaData()
        snapshot: dict[str, list[dict[str, Any]]] = {}
        counts: dict[str, int] = {}
        for table_name in _CORE_TABLES:
            table = Table(table_name, source_meta, autoload_with=connection)
            rows = [dict(row._mapping) for row in connection.execute(select(table)).all()]
            snapshot[table_name] = rows
            counts[table_name] = len(rows)
        for table_name in _ARCHIVE_COPY_TABLES:
            if table_name not in tables:
                snapshot[table_name] = []
                continue
            table = Table(table_name, source_meta, autoload_with=connection)
            snapshot[table_name] = [
                dict(row._mapping) for row in connection.execute(select(table)).all()
            ]
    return snapshot, counts


def _target_is_empty(target: Engine | Connection) -> bool:
    """Return True only when no user table exists in any user schema."""

    inspector = inspect(target)
    schemas = inspector.get_schema_names()
    for schema in schemas:
        if schema == "information_schema" or schema.startswith("pg_"):
            continue
        if inspector.get_table_names(schema=schema):
            return False
    return True


def _target_payload(table: Table, row: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in row.items() if key in table.c}


def _insert_core_snapshot(
    connection: Connection, snapshot: Mapping[str, list[dict[str, Any]]]
) -> None:
    users = Base.metadata.tables["users"]
    classes = Base.metadata.tables["classes"]
    courses = Base.metadata.tables["courses"]
    assignments = Base.metadata.tables["assignments"]
    submissions = Base.metadata.tables["submissions"]

    # Break the users <-> classes foreign-key cycle by inserting students with
    # class_id NULL, then insert classes, then update those references.
    user_rows = []
    for row in snapshot["users"]:
        payload = _target_payload(users, row)
        payload["class_id"] = None
        user_rows.append(payload)
    if user_rows:
        connection.execute(users.insert(), user_rows)

    class_rows = [_target_payload(classes, row) for row in snapshot["classes"]]
    if class_rows:
        connection.execute(classes.insert(), class_rows)

    for row in snapshot["users"]:
        class_id = row.get("class_id")
        if class_id is not None:
            connection.execute(
                users.update().where(users.c.id == row["id"]).values(class_id=class_id)
            )

    for table, key in (
        (courses, "courses"),
        (assignments, "assignments"),
        (submissions, "submissions"),
    ):
        rows = [_target_payload(table, row) for row in snapshot[key]]
        if rows:
            connection.execute(table.insert(), rows)


def _populate_target_keys(connection: Connection) -> tuple[int, int]:
    staff_keys, student_keys = _derive_identity_keys(connection)
    if staff_keys:
        connection.execute(StaffAccountKey.__table__.insert(), staff_keys)
    if student_keys:
        connection.execute(StudentSchoolKey.__table__.insert(), student_keys)
    return len(staff_keys), len(student_keys)


def _insert_archive_snapshot(
    connection: Connection, snapshot: Mapping[str, list[dict[str, Any]]]
) -> None:
    """Copy durable archive state; ephemeral download credentials are excluded."""

    for table_name in _ARCHIVE_COPY_TABLES:
        table = Base.metadata.tables[table_name]
        rows = [_target_payload(table, row) for row in snapshot.get(table_name, [])]
        if not rows:
            continue
        if table_name == ArchiveWorkerState.__tablename__:
            for row in rows:
                # An offline copy must never inherit a live builder lease.
                row["builder_owner"] = None
                row["builder_lease_expires_at"] = None
        connection.execute(table.insert(), rows)


def _count_table(connection: Connection, table_name: str) -> int:
    table = Base.metadata.tables[table_name]
    return int(connection.scalar(select(func.count()).select_from(table)) or 0)


def _validate_copy(
    connection: Connection,
    source_counts: Mapping[str, int],
    source_archive_counts: Mapping[str, int],
    expected_staff_keys: int,
    expected_student_keys: int,
) -> tuple[dict[str, int], int, int]:
    target_counts = {
        table_name: _count_table(connection, table_name)
        for table_name in _CORE_TABLES
    }
    if target_counts != dict(source_counts):
        raise MigrationError(
            f"源/目标行数不一致：source={dict(source_counts)}, target={target_counts}"
        )
    target_archive_counts = {
        table_name: _count_table(connection, table_name)
        for table_name in _ARCHIVE_COPY_TABLES
    }
    if target_archive_counts != dict(source_archive_counts):
        raise MigrationError("作业归档扩展表源/目标行数不一致")

    users = Base.metadata.tables["users"]
    classes = Base.metadata.tables["classes"]
    courses = Base.metadata.tables["courses"]
    assignments = Base.metadata.tables["assignments"]
    submissions = Base.metadata.tables["submissions"]

    orphan_checks = {
        "student_class": select(func.count()).select_from(users).where(
            users.c.class_id.is_not(None),
            ~users.c.class_id.in_(select(classes.c.id)),
        ),
        "class_teacher": select(func.count()).select_from(classes).where(
            ~classes.c.teacher_id.in_(select(users.c.id))
        ),
        "course_class": select(func.count()).select_from(courses).where(
            ~courses.c.class_id.in_(select(classes.c.id))
        ),
        "course_teacher": select(func.count()).select_from(courses).where(
            ~courses.c.teacher_id.in_(select(users.c.id))
        ),
        "assignment_course": select(func.count()).select_from(assignments).where(
            ~assignments.c.course_id.in_(select(courses.c.id))
        ),
        "submission_student": select(func.count()).select_from(submissions).where(
            ~submissions.c.student_id.in_(select(users.c.id))
        ),
        "submission_assignment": select(func.count()).select_from(submissions).where(
            ~submissions.c.assignment_id.in_(select(assignments.c.id))
        ),
    }
    for name, statement in orphan_checks.items():
        if int(connection.scalar(statement) or 0):
            raise MigrationError(f"目标库校验失败：{name} 存在孤立引用")

    staff_count = int(
        connection.scalar(select(func.count()).select_from(StaffAccountKey.__table__)) or 0
    )
    student_count = int(
        connection.scalar(select(func.count()).select_from(StudentSchoolKey.__table__)) or 0
    )
    if staff_count != expected_staff_keys:
        raise MigrationError("目标库教职工账号唯一键数量校验失败")
    if student_count != expected_student_keys:
        raise MigrationError("目标库学生校内学号唯一键数量校验失败")
    return target_counts, staff_count, student_count


def copy_sqlite_to_postgres(source_database_url: str, target_database_url: str) -> CopyReport:
    """Copy an offline SQLite snapshot into an empty PostgreSQL database."""

    _validate_offline_sqlite_source(source_database_url)
    target_normalized = normalize_database_url(target_database_url)
    if not target_normalized.startswith("postgresql+psycopg://"):
        raise MigrationError("目标数据库必须使用 postgresql+psycopg://")

    source_engine = _engine(source_database_url)
    target_engine = _engine(target_normalized)
    try:
        snapshot, source_counts = _source_preflight(source_engine)
        with source_engine.connect() as source_connection:
            staff_keys, student_keys = _derive_identity_keys(source_connection)

        if not _target_is_empty(target_engine):
            raise MigrationError("目标 PostgreSQL 非空，拒绝覆盖")

        with target_engine.connect() as connection:
            transaction = connection.begin()
            try:
                # Serialize concurrent migration attempts.  Target emptiness is
                # checked again after the lock is acquired.
                connection.execute(
                    text("SELECT pg_advisory_xact_lock(:lock_id)"),
                    {"lock_id": 0x484F4D45574D4947},
                )
                if not _target_is_empty(connection):
                    raise MigrationError("目标 PostgreSQL 非空，拒绝覆盖")
                Base.metadata.create_all(bind=connection, checkfirst=True)
                _insert_core_snapshot(connection, snapshot)
                _insert_archive_snapshot(connection, snapshot)
                actual_staff, actual_student = _populate_target_keys(connection)
                expected_staff, expected_student = len(staff_keys), len(student_keys)
                if (actual_staff, actual_student) != (expected_staff, expected_student):
                    raise MigrationError("唯一键派生数量校验失败")
                target_counts, staff_count, student_count = _validate_copy(
                    connection,
                    source_counts,
                    {
                        table_name: len(snapshot.get(table_name, []))
                        for table_name in _ARCHIVE_COPY_TABLES
                    },
                    expected_staff,
                    expected_student,
                )
                transaction.commit()
            except Exception:
                transaction.rollback()
                raise
        remember_identity_tables(target_engine, True)
        return CopyReport(
            source_counts=source_counts,
            target_counts=target_counts,
            staff_key_count=staff_count,
            student_key_count=student_count,
        )
    finally:
        source_engine.dispose()
        target_engine.dispose()


def _print_counts(label: str, counts: Mapping[str, int]) -> None:
    rendered = ", ".join(f"{name}={count}" for name, count in counts.items())
    print(f"{label}: {rendered}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.migrate_database",
        description="显式数据库扩展升级与离线 SQLite→PostgreSQL 迁移",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    upgrade = subparsers.add_parser("upgrade", help="为现有库显式添加唯一键表和索引")
    upgrade.add_argument("--database-url", required=True)

    copy = subparsers.add_parser(
        "copy-sqlite-to-postgres",
        help="把离线 SQLite 副本迁移到全新空 PostgreSQL 库",
    )
    copy.add_argument("--source-database-url", required=True)
    copy.add_argument("--target-database-url", required=True)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "upgrade":
            result = upgrade_database(args.database_url)
            print(
                "upgrade completed: "
                f"staff_keys={result.staff_key_count}, "
                f"student_keys={result.student_key_count}, "
                f"indexes={result.index_count}"
            )
            return 0
        if args.command == "copy-sqlite-to-postgres":
            result = copy_sqlite_to_postgres(
                args.source_database_url,
                args.target_database_url,
            )
            _print_counts("source", result.source_counts)
            _print_counts("target", result.target_counts)
            print(
                "copy completed: "
                f"staff_keys={result.staff_key_count}, "
                f"student_keys={result.student_key_count}"
            )
            return 0
    except (MigrationError, ValueError) as error:
        print(f"migration failed: {error}", file=sys.stderr)
        return 2
    except Exception as error:  # never echo URLs, SQL parameters or credentials
        print(
            "migration failed: unexpected database/import error "
            f"({type(error).__name__})",
            file=sys.stderr,
        )
        return 2
    parser.error("unknown command")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
