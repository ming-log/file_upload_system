"""Cross-dialect short write lock for one assignment.

Deadline changes, student resubmits/resumable finalization and archive snapshot
publication must serialize on the same assignment row.  PostgreSQL uses
``SELECT ... FOR UPDATE``; SQLite has no row-level lock, so this helper opens a
short ``BEGIN IMMEDIATE`` transaction instead.

The context manager owns and commits the transaction.  Callers must not have
uncommitted writes when entering it.  It deliberately does not hold a database
transaction while archive bytes are being written to object storage.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Assignment
from app.repository import Repository

__all__ = ["assignment_write_lock"]


@contextmanager
def assignment_write_lock(
    repository: Repository, assignment_id: str
) -> Iterator[Assignment]:
    """Lock and yield the assignment, then commit the caller's short updates.

    ``ArchiveWorkerService`` uses this for snapshot capture and final publish.
    Upload/finalize routes should use the same helper so neither side can change
    the accepted submission set between the final snapshot comparison and the
    archive row becoming visible.
    """

    session: Session = repository.session
    if session.new or session.dirty or session.deleted:
        raise RuntimeError("进入作业写锁前必须结束未提交的写操作")
    try:
        # Authentication and permission checks normally leave an implicit read
        # transaction open.  End only that read snapshot before taking SQLite's
        # database write lock or refreshing the PostgreSQL row lock.
        if session.in_transaction():
            session.commit()
        if session.get_bind().dialect.name == "sqlite":
            session.connection().exec_driver_sql("PRAGMA busy_timeout=5000")
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        assignment = session.scalar(
            select(Assignment)
            .where(Assignment.id == assignment_id)
            .with_for_update()
        )
        if assignment is None:
            raise LookupError("assignment-not-found")
        yield assignment
        session.commit()
    except Exception:
        session.rollback()
        raise
