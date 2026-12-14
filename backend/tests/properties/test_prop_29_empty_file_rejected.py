"""Property 29：缺失或 0 字节文件在存储前被拒绝。"""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest
from fastapi import BackgroundTasks
from starlette.requests import Request, HTTPException
from hypothesis import given, settings, strategies as st
from sqlalchemy import func, select

from app.adapters.email_service import EmailService
from app.adapters.storage_service import FakeStorageService
from app.api.routes.submissions import submit_assignment
from app.services.transfer_service import TransferLimits
from app.core.errors import ErrorCode
from app.models import Submission
from tests.support import current_user, fresh_repository, seed_scene, upload_file

_NOW = datetime(2024, 1, 1, 12)


async def _noop_sender(recipient: str, body: str) -> None:
    return None


@pytest.mark.property
@settings(max_examples=100)
@given(filename=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=1, max_size=20).map(lambda s: f"{s}.pdf"))
def test_empty_file_submission_rejected(filename: str) -> None:
    with fresh_repository() as repo:
        scene = seed_scene(repo, now=_NOW)
        storage = FakeStorageService()
        email = EmailService(sender=_noop_sender)
        with pytest.raises(HTTPException) as caught:
            asyncio.run(
                submit_assignment(
                    assignment_id=scene.assignment.id,
                    background_tasks=BackgroundTasks(),
                    request=Request({"type": "http", "headers": []}),
                    file=None,
                    files=[upload_file(filename, b"")],
                    comment="",
                    current=current_user(scene.student),
                    repository=repo,
                    storage=storage,
                    email_service=email,
                    now=_NOW,
                    limits=TransferLimits(),
                )
            )
        assert caught.value.detail["error_code"] == ErrorCode.EMPTY_FILE.value
        assert storage.save_call_count == 0
        assert repo.session.scalar(select(func.count()).select_from(Submission)) == 0
