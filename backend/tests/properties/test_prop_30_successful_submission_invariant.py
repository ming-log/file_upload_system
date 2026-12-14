"""Property 30：成功提交恰好保存文件一次并写入一条覆盖式提交记录。"""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest
from fastapi import BackgroundTasks
from starlette.requests import Request
from hypothesis import given, settings, strategies as st
from sqlalchemy import func, select

from app.adapters.email_service import EmailService
from app.adapters.storage_service import FakeStorageService
from app.api.routes.submissions import submit_assignment
from app.services.transfer_service import TransferLimits
from app.models import Submission
from tests.support import current_user, fresh_repository, seed_scene, upload_file

_NOW = datetime(2024, 1, 1, 12)
_filename_base = st.text(
    alphabet=st.characters(min_codepoint=ord("0"), max_codepoint=ord("z"), whitelist_categories=("Lu", "Ll", "Nd")),
    min_size=1,
    max_size=20,
)


async def _noop_sender(recipient: str, body: str) -> None:
    return None


@pytest.mark.property
@settings(max_examples=100)
@given(base=_filename_base, content=st.binary(min_size=1, max_size=64))
def test_successful_submission_invariant(base: str, content: bytes) -> None:
    with fresh_repository() as repo:
        scene = seed_scene(repo, now=_NOW)
        storage = FakeStorageService()
        payload = asyncio.run(
            submit_assignment(
                assignment_id=scene.assignment.id,
                background_tasks=BackgroundTasks(),
                request=Request({"type": "http", "headers": []}),
                file=None,
                files=[upload_file(f"{base}.pdf", content)],
                comment="备注",
                current=current_user(scene.student),
                repository=repo,
                storage=storage,
                email_service=EmailService(sender=_noop_sender),
                now=_NOW,
                limits=TransferLimits(),
            )
        )
        assert payload["id"]
        assert storage.save_call_count == 1
        assert len(storage.objects) == 1
        assert repo.session.scalar(select(func.count()).select_from(Submission)) == 1
        submission = repo.get_submission(payload["id"])
        assert submission is not None
        assert submission.student_id == scene.student.id
        assert submission.assignment_id == scene.assignment.id
        assert _NOW <= submission.submitted_at < _NOW + __import__("datetime").timedelta(seconds=5)
        assert submission.files[0]["name"] == f"{base}.pdf"
        assert submission.files[0]["storageId"] in storage.objects
