"""可复现的存储故障注入与并发资源回收回归。

本文件不访问网络或真实服务：SQLite 位于 tmp_path，上传统一走临时目录，
存储使用固定线程池中的阻塞替身，邮件为 no-op。测试模拟 5 秒阻塞、100 ms
超时和 20 路并发。
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.adapters.email_service import EmailService
from app.adapters.storage_service import (
    StorageResult,
    _run_with_timeout,
)
from app.api.deps import (
    get_email_service,
    get_repository,
    get_storage_service,
    now_provider,
)
from app.db import create_all, create_db_engine, create_session_factory
from app.main import create_app
from app.repository import Repository
from app.services.auth_service import AuthService
from app.services.password_service import hash_password
from app.services.transfer_service import TransferLimits, get_transfer_limits

NOW = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
PASSWORD = "Fault#2026"


async def _discard_email(_recipient: str | None, _body: str) -> None:
    return None


def _mail_service() -> EmailService:
    return EmailService(sender=_discard_email, timeout_seconds=0.1, max_retries=0)


class BlockingTimeoutStorage:
    """Storage double whose worker blocks longer than the configured API timeout."""

    def __init__(self, block_seconds: float = 5.0) -> None:
        self.block_seconds = block_seconds
        self.save_calls = 0
        self.delete_calls = 0
        self._lock = threading.Lock()

    def save_file(
        self,
        _object_name: str,
        _path: str,
        _size: int,
        timeout_seconds: float = 30.0,
        prefix: str | None = None,
    ) -> StorageResult:
        del prefix
        with self._lock:
            self.save_calls += 1

        def block(cancel: threading.Event) -> None:
            del cancel
            time.sleep(self.block_seconds)

        _, error = _run_with_timeout(block, timeout_seconds)
        assert error is not None
        return StorageResult.timeout()

    def delete(self, _storage_id: str) -> bool:
        with self._lock:
            self.delete_calls += 1
        return True


def _rss_bytes() -> int | None:
    try:
        page_size = int(os.sysconf("SC_PAGE_SIZE"))
        with open("/proc/self/statm", "r", encoding="ascii") as statm:
            fields = statm.read().split()
        return int(fields[1]) * page_size
    except (OSError, ValueError, IndexError):
        return None


def _storage_thread_count() -> int:
    return sum(
        1
        for thread in threading.enumerate()
        if thread.name.startswith("storage-io")
    )


@dataclass
class FaultWorld:
    app: Any
    factory: Any
    assignment_id: str
    student_ids: list[str]
    tokens: list[str]
    upload_tmp: Path
    storage: BlockingTimeoutStorage


@pytest.fixture()
def fault_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FaultWorld]:
    monkeypatch.setenv("TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TELEMETRY_LOG_REQUESTS", "false")
    upload_tmp = tmp_path / "upload-tmp"
    storage_dir = tmp_path / "storage"
    export_tmp = tmp_path / "export-tmp"
    upload_tmp.mkdir()
    storage_dir.mkdir()
    export_tmp.mkdir()

    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'fault.db'}")
    create_all(engine)
    factory = create_session_factory(engine)
    setup = factory()
    repo = Repository(setup)
    password_hash = hash_password(PASSWORD)
    student_ids: list[str] = []
    with repo.transaction():
        teacher = repo.create_user(
            role="teacher",
            account="fault-teacher",
            name="故障教师",
            email="fault-teacher@example.invalid",
            password=password_hash,
        )
        clazz = repo.create_class(
            school="故障合成大学", grade="2026", major="软件工程", teacher_id=teacher.id
        )
        course = repo.create_course(
            semester="2026 秋", name="故障课程", class_id=clazz.id, teacher_id=teacher.id
        )
        assignment = repo.create_assignment(
            title="故障作业",
            course_id=course.id,
            allowed_extensions=[".pdf"],
            max_file_size_mb=5,
            deadline=NOW.replace(tzinfo=None) + timedelta(days=30),
        )
        for index in range(20):
            student = repo.create_user(
                role="student",
                account=f"F{index:03d}",
                name=f"故障学生{index:03d}",
                email=f"fault-{index:03d}@example.invalid",
                password=password_hash,
                student_id=f"F{index:03d}",
                class_id=clazz.id,
            )
            student.email_verified = True
            student_ids.append(student.id)
    tokens: list[str] = []
    for index in range(20):
        result = AuthService(repo).login_student(
            "故障合成大学", f"F{index:03d}", PASSWORD, NOW
        )
        assert result.ok and result.token is not None
        tokens.append(result.token)

    storage = BlockingTimeoutStorage(block_seconds=5.0)
    limits = TransferLimits(
        max_files=10,
        total_bytes=20 * 1024 * 1024,
        request_bytes=25 * 1024 * 1024,
        chunk_size=1024 * 1024,
        storage_timeout_seconds=0.1,
        upload_temp_dir=str(upload_tmp),
        export_temp_dir=str(export_tmp),
    )
    app = create_app()

    def repository_dependency():
        session = factory()
        try:
            yield Repository(session)
        finally:
            session.close()

    app.dependency_overrides[get_repository] = repository_dependency
    app.dependency_overrides[get_storage_service] = lambda: storage
    app.dependency_overrides[get_email_service] = _mail_service
    app.dependency_overrides[now_provider] = lambda: NOW
    app.dependency_overrides[get_transfer_limits] = lambda: limits
    try:
        yield FaultWorld(
            app=app,
            factory=factory,
            assignment_id=assignment.id,
            student_ids=student_ids,
            tokens=tokens,
            upload_tmp=upload_tmp,
            storage=storage,
        )
    finally:
        setup.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_twenty_concurrent_blocked_uploads_timeout_and_cleanup(
    fault_world: FaultWorld,
) -> None:
    before_rss = _rss_bytes()
    before_threads = _storage_thread_count()
    transport = httpx.ASGITransport(app=fault_world.app)
    durations: list[float] = []
    statuses: list[int] = []
    error_codes: list[str] = []
    max_storage_threads = 0
    finished = asyncio.Event()

    async def monitor_threads() -> None:
        nonlocal max_storage_threads
        while not finished.is_set():
            max_storage_threads = max(max_storage_threads, _storage_thread_count())
            await asyncio.sleep(0.01)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        async def one_request(index: int) -> None:
            started = time.perf_counter()
            response = await client.post(
                f"/assignments/{fault_world.assignment_id}/submissions",
                headers={"Authorization": f"Bearer {fault_world.tokens[index]}"},
                files={
                    "files": (
                        f"fault-{index:03d}.pdf",
                        b"x" * (128 * 1024),
                        "application/pdf",
                    )
                },
                data={"comment": "故障注入"},
            )
            durations.append(time.perf_counter() - started)
            statuses.append(response.status_code)
            error_codes.append(response.json()["detail"]["error_code"])

        monitor = asyncio.create_task(monitor_threads())
        try:
            await asyncio.gather(*(one_request(index) for index in range(20)))
        finally:
            finished.set()
            await monitor

    assert statuses == [504] * 20
    assert error_codes == ["STORAGE_TIMEOUT"] * 20
    assert fault_world.storage.save_calls == 20
    assert max(durations) < 1.0
    assert max_storage_threads <= 4
    assert max_storage_threads >= 1
    assert _storage_thread_count() <= 4

    # Request temp directories disappear on the failure path and no submission is
    # committed after a storage timeout.
    assert list(fault_world.upload_tmp.iterdir()) == []
    with fault_world.factory() as session:
        repo = Repository(session)
        assert repo.list_submissions(assignment_id=fault_world.assignment_id) == []

    after_rss = _rss_bytes()
    if before_rss is not None and after_rss is not None:
        assert after_rss - before_rss < 128 * 1024 * 1024

    # Allow the deliberately blocked workers to observe their cancellation marker and
    # exit; the executor remains a fixed four-thread upper bound for future requests.
    await asyncio.sleep(5.2)
    assert _storage_thread_count() <= max(4, before_threads)
