"""Portable database constraints for namespaced identities.

The original application stored staff accounts and student numbers in the same
``users`` table without database-level uniqueness.  This module introduces two
small extension tables instead of changing the legacy business table:

* ``staff_account_keys`` constrains the admin/teacher account namespace;
* ``student_school_keys`` constrains a student number only inside one stable
  school key.

Keeping the constraints in extension tables has two important properties:

1. an old, not-yet-migrated database continues to work because the core ORM
   model and its queries do not reference these tables; and
2. a student number may equal a staff account, while duplicate staff accounts
   and duplicate student numbers in the same school are rejected atomically by
   the database.

The tables are created by an explicit migration command (or during creation of
a brand-new empty database).  Application import never adds them to an existing
business database.
"""

from __future__ import annotations

import hashlib
import re
import threading
import unicodedata
import weakref
from collections.abc import Iterable
from typing import Optional

from sqlalchemy import ForeignKey, String, UniqueConstraint, inspect
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from app.core.errors import ErrorCode
from app.db import Base

__all__ = [
    "DatabaseConstraintConflict",
    "STAFF_ACCOUNT_CONSTRAINT",
    "STUDENT_SCHOOL_CONSTRAINT",
    "StaffAccountKey",
    "StudentSchoolKey",
    "normalize_account",
    "normalize_school_key",
    "constraint_error_code",
    "identity_tables_available",
    "identity_tables_in",
    "raise_if_constraint_conflict",
    "remember_identity_tables",
]

STAFF_ACCOUNT_CONSTRAINT = "uq_staff_account_keys_account"
STUDENT_SCHOOL_CONSTRAINT = "uq_student_school_keys_school_student"

_WHITESPACE = re.compile(r"\s+")
_IDENTITY_TABLE_NAMES = frozenset(
    {"staff_account_keys", "student_school_keys"}
)
_IDENTITY_TABLE_CACHE: weakref.WeakKeyDictionary[Engine, bool] = (
    weakref.WeakKeyDictionary()
)
_IDENTITY_TABLE_CACHE_LOCK = threading.Lock()


def identity_tables_in(table_names: Iterable[str]) -> bool:
    """Return whether both identity extension tables are present."""

    return _IDENTITY_TABLE_NAMES <= set(table_names)


def remember_identity_tables(engine: Engine, available: bool) -> None:
    """Cache extension-table availability for an engine without per-request SQL."""

    with _IDENTITY_TABLE_CACHE_LOCK:
        _IDENTITY_TABLE_CACHE[engine] = available


def identity_tables_available(engine: Engine) -> bool:
    """Return cached availability, inspecting an engine at most once."""

    with _IDENTITY_TABLE_CACHE_LOCK:
        if engine in _IDENTITY_TABLE_CACHE:
            return _IDENTITY_TABLE_CACHE[engine]
        available = identity_tables_in(inspect(engine).get_table_names())
        _IDENTITY_TABLE_CACHE[engine] = available
        return available


def normalize_account(value: str) -> str:
    """Normalize a login account without changing its visible identity.

    Accounts have historically been exact-match values, so only surrounding
    whitespace is removed.  Case is intentionally preserved to avoid changing
    login behavior for existing deployments.
    """

    return value.strip()


def normalize_school_key(value: str) -> str:
    """Return a stable, opaque school key derived from the school name.

    Unicode width, surrounding whitespace, internal whitespace and case are
    normalized before hashing.  This keeps the same school together even when
    class rows use harmless formatting variants.  Pinning the school rename
    operation to this deterministic value also means a migrated database and a
    newly initialized PostgreSQL database derive identical keys.
    """

    normalized = unicodedata.normalize("NFKC", value or "")
    normalized = _WHITESPACE.sub(" ", normalized.strip()).casefold()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


class StaffAccountKey(Base):
    """Unique account namespace for administrators and teachers."""

    __tablename__ = "staff_account_keys"
    __table_args__ = (
        UniqueConstraint("account", name=STAFF_ACCOUNT_CONSTRAINT),
    )

    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    account: Mapped[str] = mapped_column(String(64), nullable=False)


class StudentSchoolKey(Base):
    """Unique student-number namespace scoped by stable school key."""

    __tablename__ = "student_school_keys"
    __table_args__ = (
        UniqueConstraint(
            "school_key",
            "student_id",
            name=STUDENT_SCHOOL_CONSTRAINT,
        ),
    )

    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    school_key: Mapped[str] = mapped_column(String(64), nullable=False)
    student_id: Mapped[str] = mapped_column(String(64), nullable=False)


class DatabaseConstraintConflict(Exception):
    """A database uniqueness conflict translated to a business error code."""

    def __init__(self, error_code: ErrorCode, *, constraint_name: Optional[str] = None):
        self.error_code = error_code
        self.constraint_name = constraint_name
        super().__init__(error_code.value)


def constraint_error_code(error: IntegrityError) -> Optional[ErrorCode]:
    """Map a known uniqueness violation to a stable business error code.

    PostgreSQL exposes the violated constraint on the diagnostics object;
    SQLite only exposes its message.  Both paths are handled without including
    the raw SQL or row values in the user-facing response.
    """

    original = getattr(error, "orig", None)
    diagnostics = getattr(original, "diag", None)
    constraint_name = getattr(diagnostics, "constraint_name", None)
    message = str(original or error)

    known = {
        STAFF_ACCOUNT_CONSTRAINT: ErrorCode.DUPLICATE_ACCOUNT,
        STUDENT_SCHOOL_CONSTRAINT: ErrorCode.DUPLICATE_STUDENT_ID,
    }
    if constraint_name in known:
        return known[constraint_name]
    for name, code in known.items():
        if name in message:
            return code
    # SQLite names the indexed columns rather than the UniqueConstraint.
    if "staff_account_keys.account" in message:
        return ErrorCode.DUPLICATE_ACCOUNT
    if (
        "student_school_keys.school_key" in message
        and "student_school_keys.student_id" in message
    ):
        return ErrorCode.DUPLICATE_STUDENT_ID
    return None


def raise_if_constraint_conflict(error: IntegrityError) -> None:
    """Raise :class:`DatabaseConstraintConflict` for a known unique violation."""

    code = constraint_error_code(error)
    if code is None:
        return
    original = getattr(error, "orig", None)
    diagnostics = getattr(original, "diag", None)
    constraint_name = getattr(diagnostics, "constraint_name", None)
    raise DatabaseConstraintConflict(code, constraint_name=constraint_name) from error
