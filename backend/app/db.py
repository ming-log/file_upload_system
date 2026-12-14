"""Database engine, sessions, and empty-database initialization.

The application supports SQLite for local/default deployments and PostgreSQL
through the optional ``postgresql+psycopg://`` driver.  PostgreSQL is never
required for tests or for an existing SQLite deployment.

Startup safety
--------------

``create_all`` deliberately initializes **only an empty database**.  If any
table already exists, it performs no DDL.  This is important because importing
``app.api.deps`` runs the initializer on application startup: an existing
business database must never be altered by a simple code deployment.  Schema
extensions and indexes for existing databases are applied only through the
explicit ``app.migrate_database`` command.

Creation of a new database is serialized.  PostgreSQL uses a transaction-scoped
advisory lock; SQLite uses ``BEGIN IMMEDIATE``.  Multiple application instances
can therefore start concurrently against an empty database without racing on
``CREATE TABLE`` statements.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import StaticPool

__all__ = [
    "Base",
    "DEFAULT_DATABASE_URL",
    "create_db_engine",
    "create_session_factory",
    "create_all",
    "drop_all",
    "normalize_database_url",
    "schema_has_any_table",
]


class Base(DeclarativeBase):
    """Shared declarative base for all ORM models."""


DEFAULT_DATABASE_URL = "sqlite+pysqlite:///:memory:"
_POSTGRES_INIT_LOCK_ID = 0x484F4D45574F524B  # "HOMEWORK", within signed bigint


def normalize_database_url(database_url: str) -> str:
    """Normalize supported database URLs.

    ``postgresql://`` is accepted for operator convenience but is rewritten to
    use the explicitly supported psycopg 3 dialect.  SQLite URLs are preserved.
    """

    value = database_url.strip()
    if value.startswith("postgresql://"):
        return "postgresql+psycopg://" + value[len("postgresql://") :]
    return value


def create_db_engine(database_url: str = DEFAULT_DATABASE_URL, *, echo: bool = False) -> Engine:
    """Create a SQLAlchemy engine for SQLite or PostgreSQL.

    SQLite keeps ``check_same_thread=False`` for FastAPI/test clients and uses a
    shared ``StaticPool`` for in-memory databases.  PostgreSQL uses the psycopg
    driver, pre-ping, and a bounded pool suitable for a single application
    process.
    """

    database_url = normalize_database_url(database_url)
    connect_args: dict[str, object] = {}
    engine_kwargs: dict[str, object] = {}

    if database_url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
        if ":memory:" in database_url or "mode=memory" in database_url:
            engine_kwargs["poolclass"] = StaticPool
    elif database_url.startswith("postgresql+psycopg"):
        engine_kwargs.update(
            pool_pre_ping=True,
            pool_size=int(os.getenv("DATABASE_POOL_SIZE", "5")),
            max_overflow=int(os.getenv("DATABASE_MAX_OVERFLOW", "10")),
            pool_recycle=int(os.getenv("DATABASE_POOL_RECYCLE_SECONDS", "1800")),
        )
    elif database_url.startswith("postgresql"):
        raise ValueError("PostgreSQL 必须使用 postgresql+psycopg:// 连接串")

    engine = create_engine(
        database_url,
        echo=echo,
        future=True,
        connect_args=connect_args,
        **engine_kwargs,
    )

    if engine.dialect.name == "sqlite":
        @event.listens_for(engine, "connect")
        def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=ON")
            finally:
                cursor.close()

    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Build the application session factory."""

    return sessionmaker(
        bind=engine,
        autoflush=False,
        expire_on_commit=False,
        future=True,
        class_=Session,
    )


def _has_any_table(connection: Connection) -> bool:
    return bool(inspect(connection).get_table_names())


def schema_has_any_table(engine: Engine) -> bool:
    """Return whether the database has any user table without changing it."""

    with engine.connect() as connection:
        return _has_any_table(connection)


def create_all(engine: Engine) -> None:
    """Initialize a brand-new empty database, never migrate an existing one.

    The function imports models lazily so all tables (including the optional
    identity-key extension tables) are present in ``Base.metadata``.  Existing
    databases are left byte-for-byte unchanged.  Use
    ``python -m app.migrate_database upgrade`` for explicit extension/index
    upgrades.
    """

    # Register all core and extension models before inspecting metadata.
    from app import models  # noqa: F401  (import for model registration)
    from app.db_constraints import identity_tables_in, remember_identity_tables

    if engine.dialect.name == "postgresql":
        _create_empty_postgres_database(engine)
        return
    if engine.dialect.name == "sqlite":
        _create_empty_sqlite_database(engine)
        return

    # Non-primary dialects: retain SQLAlchemy's checkfirst behavior only for a
    # completely empty database.
    if schema_has_any_table(engine):
        with engine.connect() as connection:
            remember_identity_tables(
                engine,
                identity_tables_in(inspect(connection).get_table_names()),
            )
        return
    Base.metadata.create_all(engine, checkfirst=True)
    remember_identity_tables(engine, True)


def _create_empty_postgres_database(engine: Engine) -> None:
    from app.db_constraints import identity_tables_in, remember_identity_tables

    with engine.begin() as connection:
        connection.execute(
            text("SELECT pg_advisory_xact_lock(:lock_id)"),
            {"lock_id": _POSTGRES_INIT_LOCK_ID},
        )
        if _has_any_table(connection):
            remember_identity_tables(
                engine,
                identity_tables_in(inspect(connection).get_table_names()),
            )
            return
        Base.metadata.create_all(bind=connection, checkfirst=True)
        remember_identity_tables(engine, True)


def _create_empty_sqlite_database(engine: Engine) -> None:
    from app.db_constraints import identity_tables_in, remember_identity_tables

    # Fast read-only probe avoids taking a write lock for the common case of an
    # already initialized database.
    if schema_has_any_table(engine):
        with engine.connect() as connection:
            remember_identity_tables(
                engine,
                identity_tables_in(inspect(connection).get_table_names()),
            )
        return

    with engine.connect() as connection:
        try:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            if _has_any_table(connection):
                remember_identity_tables(
                    engine,
                    identity_tables_in(inspect(connection).get_table_names()),
                )
                connection.rollback()
                return
            Base.metadata.create_all(bind=connection, checkfirst=True)
            remember_identity_tables(engine, True)
            connection.commit()
        except OperationalError:
            connection.rollback()
            # Another process may have finished first.  If so, startup can
            # continue without applying any further DDL.
            if _has_any_table(connection):
                remember_identity_tables(
                    engine,
                    identity_tables_in(inspect(connection).get_table_names()),
                )
                return
            raise


@contextmanager
def explicit_schema_transaction(engine: Engine) -> Iterator[Connection]:
    """Open an explicit migration transaction with a cross-process lock.

    This helper is used only by migration/admin commands, never by app import.
    PostgreSQL uses an advisory transaction lock; SQLite uses ``BEGIN
    IMMEDIATE`` so concurrent migration invocations are serialized.
    """

    with engine.connect() as connection:
        try:
            if engine.dialect.name == "postgresql":
                connection.execute(
                    text("SELECT pg_advisory_xact_lock(:lock_id)"),
                    {"lock_id": _POSTGRES_INIT_LOCK_ID + 1},
                )
            elif engine.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                connection.begin()
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise


def drop_all(engine: Engine) -> None:
    """Drop all ORM tables (test/reset helper only)."""

    from app import models  # noqa: F401

    Base.metadata.drop_all(engine)
