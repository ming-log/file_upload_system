"""Property 31：存储失败/超时零重试、零提交记录并映射对应错误码。"""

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
_filename_base = st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=20)


async def _noop_sender(recipient: str, body: str) -> None:
    return None


@pytest.mark.property
@settings(max_examples=100)
@given(
    base=_filename_base,
    content=st.binary(min_size=1, max_size=1024),
    failure_mode=st.sampled_from(["fail", "timeout"]),
)
def test_storage_failure_no_retry_no_record(
    base: str, content: bytes, failure_mode: str
) -> None:
    with fresh_repository() as repo:
        scene = seed_scene(repo, now=_NOW)
        storage = FakeStorageService(
            fail=failure_mode == "fail", timeout=failure_mode == "timeout"
        )
        with pytest.raises(HTTPException) as caught:
            asyncio.run(
                submit_assignment(
                    assignment_id=scene.assignment.id,
                    background_tasks=BackgroundTasks(),
                    request=Request({"type": "http", "headers": []}),
                    file=None,
                    files=[upload_file(base + ".pdf", content)],
                    comment="",
                    current=current_user(scene.student),
                    repository=repo,
                    storage=storage,
                    email_service=EmailService(sender=_noop_sender),
                    now=_NOW,
                    limits=TransferLimits(),
                )
            )
        expected = (
            ErrorCode.STORAGE_FAILED
            if failure_mode == "fail"
            else ErrorCode.STORAGE_TIMEOUT
        )
        assert caught.value.detail["error_code"] == expected.value
        assert storage.save_call_count == 1
        assert repo.session.scalar(select(func.count()).select_from(Submission)) == 0
