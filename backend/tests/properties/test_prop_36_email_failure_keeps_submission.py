"""Property 36：邮件最终失败不向调用方抛出，也不影响已落库提交。"""

from __future__ import annotations

import asyncio
import logging

import pytest
from hypothesis import given, settings, strategies as st
from sqlalchemy import select

from app.adapters.email_service import EmailService, SubmissionRecord
from app.models import Submission
from tests.support import fresh_repository, seed_scene

_FIXED_NOW = __import__("datetime").datetime(2024, 1, 1, 12)
_non_blank = st.text(min_size=1, max_size=40).filter(lambda s: s.strip() != "")


class _FailingSender:
    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, recipient: str, body: str) -> None:
        self.calls += 1
        raise RuntimeError("SMTP 连接失败（fake）")


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


async def _noop_sleep(_seconds: float) -> None:
    return None


@pytest.mark.property
@settings(max_examples=100)
@given(
    assignment_title=_non_blank,
    email=_non_blank,
    file_name=_non_blank,
    submitted_at=st.datetimes(),
)
def test_email_final_failure_keeps_submission_and_does_not_raise(
    assignment_title: str, email: str, file_name: str, submitted_at
) -> None:
    with fresh_repository() as repo:
        scene = seed_scene(repo, now=_FIXED_NOW)
        with repo.transaction():
            submission = repo.create_submission(
                student_id=scene.student.id,
                assignment_id=scene.assignment.id,
                files=[{"name": file_name, "size": 1, "type": ".pdf", "storageId": "obj-1"}],
                comment="",
                submitted_at=submitted_at,
            )

        handler = _ListHandler()
        logger = logging.getLogger(f"test_prop36.{id(handler)}")
        logger.handlers.clear()
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        sender = _FailingSender()
        service = EmailService(sender=sender, sleep=_noop_sleep, logger=logger)
        record = SubmissionRecord(
            submission_id=submission.id,
            assignment_title=assignment_title,
            submitted_at=submitted_at,
            file_name=file_name,
        )

        assert asyncio.run(service.notify_submission(record, email)) is None
        assert sender.calls == 3
        errors = [r.getMessage() for r in handler.records if r.levelno == logging.ERROR]
        assert any(submission.id in message for message in errors)

        stored = repo.session.scalar(select(Submission).where(Submission.id == submission.id))
        assert stored is not None
        assert stored.files[0]["name"] == file_name
        assert stored.submitted_at == submitted_at
