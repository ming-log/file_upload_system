"""Property 32：一次多文件提交中每个 storageId 唯一且一一对应一个文件。"""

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


async def _noop_sender(recipient: str, body: str) -> None:
    return None


@pytest.mark.property
@settings(max_examples=100)
@given(n=st.integers(min_value=1, max_value=10))
def test_storage_id_one_to_one_with_submission_files(n: int) -> None:
    with fresh_repository() as repo:
        scene = seed_scene(repo, now=_NOW)
        storage = FakeStorageService()
        payload = asyncio.run(
            submit_assignment(
                assignment_id=scene.assignment.id,
                background_tasks=BackgroundTasks(),
                request=Request({"type": "http", "headers": []}),
                file=None,
                files=[upload_file(f"f{i}.pdf", b"data") for i in range(n)],
                comment="",
                current=current_user(scene.student),
                repository=repo,
                storage=storage,
                email_service=EmailService(sender=_noop_sender),
                now=_NOW,
                limits=TransferLimits(),
            )
        )
        assert storage.save_call_count == n
        assert repo.session.scalar(select(func.count()).select_from(Submission)) == 1
        submission = repo.get_submission(payload["id"])
        assert submission is not None
        storage_ids = [item["storageId"] for item in submission.files]
        assert len(storage_ids) == n
        assert len(set(storage_ids)) == n
        assert set(storage_ids) == set(storage.objects)
