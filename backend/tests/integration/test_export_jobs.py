"""异步导出任务：持久化、领取、权限、下载与生命周期回归。"""

from __future__ import annotations

import io
import threading
import time
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, inspect, select, update

import app.services.export_job_service as export_job_service_module
from app.adapters.storage_service import FakeStorageService
from app.api.deps import CurrentUser, get_repository, get_storage_service, now_provider
from app.api.routes.export_jobs import get_transfer_limits
from app.core.clock import now_cn_naive
from app.db import Base, create_db_engine, create_session_factory
from app.main import create_app
from app.repository import Repository
from app.services.auth_service import AuthService
from app.services.export_job_service import (
    ExportJobService,
    ExportJobStore,
    _EXPORT_DOWNLOAD_TOKENS,
    _EXPORT_JOBS,
    run_cleanup_loop,
)
from app.services.password_service import hash_password
from app.services.transfer_service import TransferLimits

NOW = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
PASSWORD = "pw123456"


@pytest.fixture()
def db(tmp_path: Path) -> Iterator[tuple[Repository, Path]]:
    path = tmp_path / "app.db"
    engine = create_db_engine(f"sqlite+pysqlite:///{path}")
    Base.metadata.create_all(engine)
    session = create_session_factory(engine)()
    try:
        yield Repository(session), path
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def world(db: tuple[Repository, Path]) -> dict[str, str]:
    repo, _ = db
    with repo.transaction():
        admin = repo.create_user(
            role="admin",
            account="admin",
            name="管理员",
            email="admin@example.com",
            password=hash_password(PASSWORD),
        )
        teacher = repo.create_user(
            role="teacher",
            account="teacher-a",
            name="教师甲",
            email="ta@example.com",
            password=hash_password(PASSWORD),
        )
        teacher_b = repo.create_user(
            role="teacher",
            account="teacher-b",
            name="教师乙",
            email="tb@example.com",
            password=hash_password(PASSWORD),
        )
        clazz = repo.create_class(
            school="测试大学", grade="2026", major="软件工程", teacher_id=teacher.id
        )
        other_class = repo.create_class(
            school="测试大学", grade="2026", major="计算机", teacher_id=teacher_b.id
        )
        course = repo.create_course(
            semester="2026 秋", name="安全导出", class_id=clazz.id, teacher_id=teacher.id
        )
        other_course = repo.create_course(
            semester="2026 秋", name="其他课程", class_id=other_class.id, teacher_id=teacher_b.id
        )
        assignment = repo.create_assignment(
            title="第一次作业",
            content="说明",
            course_id=course.id,
            allowed_extensions=[".pdf"],
            max_file_size_mb=5,
            deadline=datetime(2029, 1, 1, 10, 0),
        )
        other_assignment = repo.create_assignment(
            title="其他作业",
            course_id=other_course.id,
            allowed_extensions=[".pdf"],
            max_file_size_mb=5,
            deadline=datetime(2029, 1, 1, 10, 0),
        )
        student = repo.create_user(
            role="student",
            account="S001",
            name="=HYPERLINK(\"x\") 学生",
            email="s1@example.com",
            password=hash_password(PASSWORD),
            student_id="S001",
            class_id=clazz.id,
        )
        student.email_verified = True
        repo.create_submission(
            student_id=student.id,
            assignment_id=assignment.id,
            files=[
                {"name": "ok.pdf", "size": 7, "type": ".pdf", "storageId": "ok-1"},
                {"name": "missing.pdf", "size": 1, "type": ".pdf", "storageId": "missing-1"},
            ],
            comment="含,逗号",
            submitted_at=datetime(2026, 12, 1, 10, 0),
        )
    return {
        "admin": admin.id,
        "teacher": teacher.id,
        "teacher_b": teacher_b.id,
        "class": clazz.id,
        "other_class": other_class.id,
        "course": course.id,
        "other_course": other_course.id,
        "assignment": assignment.id,
        "other_assignment": other_assignment.id,
        "student": student.id,
    }


@pytest.fixture()
def storage() -> FakeStorageService:
    service = FakeStorageService()
    service.objects["ok-1"] = b"payload"
    return service


class FlakyReadStorage(FakeStorageService):
    def __init__(self) -> None:
        super().__init__()
        self.read_error_remaining = 1

    def open_stream(self, storage_id: str):
        data = self.objects[storage_id]

        class Stream:
            def __init__(self) -> None:
                self.position = 0
                self.failed_once = False

            def read(_self, size: int = -1) -> bytes:
                if not _self.failed_once and self.read_error_remaining:
                    self.read_error_remaining -= 1
                    _self.failed_once = True
                    raise OSError("simulated read failure")
                end = len(data) if size < 0 else min(len(data), _self.position + size)
                chunk = data[_self.position:end]
                _self.position = end
                return chunk

            def close(_self) -> None:
                return None

        return Stream()


def _token(repo: Repository, account: str) -> str:
    result = AuthService(repo).login(account, PASSWORD, NOW)
    assert result.ok and result.token
    return result.token


def _headers(repo: Repository, account: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {_token(repo, account)}"}


def _client(
    repo: Repository,
    storage: FakeStorageService,
    tmp_path: Path,
) -> TestClient:
    app = create_app()
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_storage_service] = lambda: storage
    app.dependency_overrides[now_provider] = lambda: NOW
    app.dependency_overrides[get_transfer_limits] = lambda: TransferLimits(
        export_temp_dir=str(tmp_path / "exports"),
        export_max_bytes=8 * 1024 * 1024,
        export_timeout_seconds=30,
    )
    return TestClient(app)


def _wait_for(client: TestClient, headers: dict[str, str], job_id: str) -> dict:
    deadline = time.monotonic() + 8
    last: dict = {}
    while time.monotonic() < deadline:
        response = client.get(f"/export-jobs/{job_id}", headers=headers)
        assert response.status_code == 200, response.text
        last = response.json()
        if last["status"] in {"succeeded", "partial", "failed", "cancelled", "expired"}:
            return last
        time.sleep(0.05)
    raise AssertionError(f"export job did not settle: {last}")


@contextmanager
def _capture_statements(engine: Any) -> Iterator[list[str]]:
    statements: list[str] = []

    def record(
        _connection: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _many: Any,
    ) -> None:
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", record)


def _is_write_statement(statement: str) -> bool:
    command = statement.lstrip().split(None, 1)[0].upper()
    return command in {"INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "ALTER"}


def _create_expired_artifact(
    service: ExportJobService,
    owner: CurrentUser,
) -> tuple[str, Path]:
    job = service.store.create_job(
        owner=owner,
        scope_type="course",
        scope_id="scope-for-cleanup",
        scope_name="过期清理",
        export_type="status",
    )
    claimed = service.store.claim_next(worker_id="cleanup-fixture", lease_seconds=60)
    assert claimed is not None and claimed["id"] == job["id"]
    artifact = service.store.export_root / job["id"] / "export.zip"
    artifact.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    artifact.write_bytes(b"expired artifact")
    assert service.store.finish_succeeded(
        job["id"],
        str(claimed["claim_token"]),
        artifact_path=str(artifact),
        artifact_filename="export.zip",
        artifact_media_type="application/zip",
        artifact_bytes=artifact.stat().st_size,
        missing_count=0,
        files_done=1,
        files_total=1,
        result={"missing": [], "missingCount": 0},
    )
    completed = service.store.get_job(job["id"])
    assert completed is not None
    service.store.create_download_token(completed, ttl_seconds=60)
    past = now_cn_naive() - timedelta(seconds=1)
    with service.engine.begin() as connection:
        connection.execute(
            update(_EXPORT_JOBS)
            .where(_EXPORT_JOBS.c.id == job["id"])
            .values(expires_at=past)
        )
        connection.execute(
            update(_EXPORT_DOWNLOAD_TOKENS)
            .where(_EXPORT_DOWNLOAD_TOKENS.c.job_id == job["id"])
            .values(expires_at=past)
        )
    return job["id"], artifact


def test_schema_created_lazily_not_on_app_import(
    db: tuple[Repository, Path],
    storage: FakeStorageService,
    world: dict[str, str],
    tmp_path: Path,
) -> None:
    repo, _ = db
    engine = repo.session.get_bind()
    assert "export_jobs" not in inspect(engine).get_table_names()
    client = _client(repo, storage, tmp_path)
    with client:
        assert client.get("/health").status_code == 200
        assert "export_jobs" not in inspect(engine).get_table_names()
        response = client.get("/export-jobs", headers=_headers(repo, "teacher-a"))
        assert response.status_code == 200
        assert "export_jobs" in inspect(engine).get_table_names()


def test_inline_job_partial_missing_and_one_time_download(
    db: tuple[Repository, Path],
    storage: FakeStorageService,
    world: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _ = db
    monkeypatch.setenv("EXPORT_JOB_DIR", str(tmp_path / "job-artifacts"))
    monkeypatch.setenv("EXPORT_JOB_INLINE_WORKER", "true")
    headers = _headers(repo, "teacher-a")
    with _client(repo, storage, tmp_path) as client:
        created = client.post(
            "/export-jobs",
            headers=headers,
            json={"scopeType": "assignment", "scopeId": world["assignment"], "exportType": "archive"},
        )
        assert created.status_code == 200, created.text
        job = _wait_for(client, headers, created.json()["id"])
        assert job["status"] == "partial"
        assert job["progress"] == 100
        assert job["missingCount"] == 1
        assert job["result"]["missing"][0]["file"] == "missing.pdf"
        assert "storageId" not in job["result"]["missing"][0]
        assert job["downloadable"] is True

        token_response = client.post(f"/export-jobs/{job['id']}/download-token", headers=headers)
        assert token_response.status_code == 200, token_response.text
        token_payload = token_response.json()
        assert token_payload["url"].startswith("/api/export-jobs/downloads/")
        download_url = token_payload["url"].removeprefix("/api")
        downloaded = client.get(download_url)
        assert downloaded.status_code == 200, downloaded.text
        assert downloaded.headers["content-type"].startswith("application/zip")
        assert "attachment" in downloaded.headers["content-disposition"]
        archive = zipfile.ZipFile(io.BytesIO(downloaded.content))
        assert archive.testzip() is None
        assert any(name.endswith("提交状态表.csv") for name in archive.namelist())
        assert any(name.endswith("manifest.json") for name in archive.namelist())
        reused = client.get(download_url)
        assert reused.status_code == 410
        assert reused.json()["detail"]["error_code"] == "EXPORT_DOWNLOAD_USED"


def test_status_only_export_works_without_submissions(
    db: tuple[Repository, Path],
    storage: FakeStorageService,
    world: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _ = db
    monkeypatch.setenv("EXPORT_JOB_DIR", str(tmp_path / "job-artifacts"))
    headers = _headers(repo, "teacher-a")
    with _client(repo, storage, tmp_path) as client:
        created = client.post(
            "/export-jobs",
            headers=headers,
            json={"scopeType": "course", "scopeId": world["course"], "exportType": "status"},
        )
        assert created.status_code == 200, created.text
        job = _wait_for(client, headers, created.json()["id"])
        assert job["status"] == "succeeded"
        assert job["result"]["missingCount"] == 0
        token = client.post(f"/export-jobs/{job['id']}/download-token", headers=headers).json()
        downloaded = client.get(token["url"].removeprefix("/api"))
        assert downloaded.status_code == 200
        assert downloaded.headers["content-type"].startswith("text/csv")
        assert downloaded.content.startswith(b"\xef\xbb\xbf")
        assert "提交状态表.csv" in unquote(downloaded.headers["content-disposition"])


def test_cross_user_isolation_and_auth_change_blocks_download(
    db: tuple[Repository, Path],
    storage: FakeStorageService,
    world: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _ = db
    monkeypatch.setenv("EXPORT_JOB_DIR", str(tmp_path / "job-artifacts"))
    headers_a = _headers(repo, "teacher-a")
    headers_b = _headers(repo, "teacher-b")
    with _client(repo, storage, tmp_path) as client:
        created = client.post(
            "/export-jobs",
            headers=headers_a,
            json={"scopeType": "assignment", "scopeId": world["assignment"], "exportType": "status"},
        )
        job = _wait_for(client, headers_a, created.json()["id"])
        assert client.get(f"/export-jobs/{job['id']}", headers=headers_b).status_code == 404
        assert client.get("/export-jobs", headers=headers_b).json()["total"] == 0
        assert client.post(f"/export-jobs/{job['id']}/download-token", headers=headers_b).status_code == 404
        token = client.post(f"/export-jobs/{job['id']}/download-token", headers=headers_a).json()

    # 班级授权转给其他教师后，已经签发的短时凭据也必须重新核对资源归属。
    with repo.transaction():
        clazz = repo.get_class(world["class"])
        assert clazz is not None
        clazz.teacher_id = world["teacher_b"]
    with _client(repo, storage, tmp_path) as client:
        denied_resource = client.get(token["url"].removeprefix("/api"))
        assert denied_resource.status_code == 403
        assert denied_resource.json()["detail"]["error_code"] == "FORBIDDEN"

    with repo.transaction():
        clazz = repo.get_class(world["class"])
        assert clazz is not None
        clazz.teacher_id = world["teacher"]
    headers_a = _headers(repo, "teacher-a")
    with _client(repo, storage, tmp_path) as client:
        token = client.post(f"/export-jobs/{job['id']}/download-token", headers=headers_a).json()

    # 现有角色变化后，即使持有一枚合法短时凭据，下载时也必须重新校验当前账号。
    with repo.transaction():
        teacher = repo.get_user(world["teacher"])
        assert teacher is not None
        teacher.role = "student"
        teacher.password = hash_password(PASSWORD)
    with _client(repo, storage, tmp_path) as client:
        denied_role = client.get(token["url"].removeprefix("/api"))
        assert denied_role.status_code == 403
        assert denied_role.json()["detail"]["error_code"] == "EXPORT_JOB_FORBIDDEN"


def test_dual_workers_atomically_claim_distinct_jobs_and_recover_expired_lease(
    db: tuple[Repository, Path],
    storage: FakeStorageService,
    world: dict[str, str],
    tmp_path: Path,
) -> None:
    repo, _ = db
    service = ExportJobService.from_repository(repo, storage, TransferLimits())
    owner = CurrentUser(role="teacher", account="teacher-a", user_id=world["teacher"])
    first = service.store.create_job(
        owner=owner,
        scope_type="assignment",
        scope_id=world["assignment"],
        scope_name="第一次作业",
        export_type="status",
    )
    second = service.store.create_job(
        owner=owner,
        scope_type="course",
        scope_id=world["course"],
        scope_name="安全导出",
        export_type="status",
    )
    barrier = threading.Barrier(2)
    claims: list[dict] = []
    errors: list[BaseException] = []

    def claim(name: str) -> None:
        try:
            barrier.wait(timeout=3)
            row = service.store.claim_next(worker_id=name, lease_seconds=60)
            if row is not None:
                claims.append(row)
        except BaseException as exc:  # pragma: no cover - 失败时用于诊断
            errors.append(exc)

    threads = [threading.Thread(target=claim, args=(f"w{i}",)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert not errors
    assert len(claims) == 2
    assert {claim["id"] for claim in claims} == {first["id"], second["id"]}

    # 把一个正在执行的任务租约置为过期，另一个 worker 可以恢复领取。
    expired_id = claims[0]["id"]
    with repo.session.get_bind().begin() as connection:
        connection.execute(
            update(_EXPORT_JOBS)
            .where(_EXPORT_JOBS.c.id == expired_id)
            .values(lease_expires_at=now_cn_naive() - timedelta(seconds=1))
        )
    recovered = service.store.claim_next(worker_id="recovery", lease_seconds=60)
    assert recovered is not None
    assert recovered["id"] == expired_id
    assert recovered["claim_token"] != claims[0]["claim_token"]


def test_cancel_retry_and_expired_cleanup(
    db: tuple[Repository, Path],
    storage: FakeStorageService,
    world: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _ = db
    monkeypatch.setenv("EXPORT_JOB_DIR", str(tmp_path / "job-artifacts"))
    monkeypatch.setenv("EXPORT_JOB_INLINE_WORKER", "false")
    service = ExportJobService.from_repository(
        repo,
        storage,
        TransferLimits(export_temp_dir=str(tmp_path / "exports")),
    )
    owner = CurrentUser(role="teacher", account="teacher-a", user_id=world["teacher"])
    for scope_type, scope_id, name in (
        ("assignment", world["assignment"], "第一次作业"),
        ("course", world["course"], "安全导出"),
    ):
        job = service.store.create_job(
            owner=owner,
            scope_type=scope_type,
            scope_id=scope_id,
            scope_name=name,
            export_type="status",
        )
        if scope_type == "assignment":
            cancel_job = job
        else:
            failed_job = job
    headers = _headers(repo, "teacher-a")
    with _client(repo, storage, tmp_path) as client:
        cancelled = client.post(f"/export-jobs/{cancel_job['id']}/cancel", headers=headers)
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"

        claimed = service.store.claim_next(worker_id="fail-worker", lease_seconds=60)
        assert claimed is not None and claimed["id"] == failed_job["id"]
        assert service.store.finish_failed(
            failed_job["id"],
            str(claimed["claim_token"]),
            error_code="STORAGE_FAILED",
            error_message="模拟失败",
            retryable=False,
        )
        failed = client.get(f"/export-jobs/{failed_job['id']}", headers=headers)
        assert failed.json()["status"] == "failed"
        retried = client.post(f"/export-jobs/{failed_job['id']}/retry", headers=headers)
        assert retried.status_code == 200
        assert retried.json()["status"] == "queued"
        cancelled_retry = client.post(f"/export-jobs/{failed_job['id']}/cancel", headers=headers)
        assert cancelled_retry.json()["status"] == "cancelled"

    # 直接完成一个任务后把过期时间调到过去；列表读取必须清理文件并标记 expired。
    completed = service.store.create_job(
        owner=owner,
        scope_type="assignment",
        scope_id=world["assignment"],
        scope_name="第一次作业",
        export_type="status",
    )
    processed = service.process_one("cleanup-worker")
    assert processed is not None
    artifact_path = Path(service.store.get_job(completed["id"])["artifact_path"])
    assert artifact_path.exists()
    with repo.session.get_bind().begin() as connection:
        connection.execute(
            update(_EXPORT_JOBS)
            .where(_EXPORT_JOBS.c.id == completed["id"])
            .values(expires_at=now_cn_naive() - timedelta(seconds=1))
        )
    result = service.list_jobs(owner, status=None, page=1, page_size=20)
    expired = next(item for item in result["items"] if item["id"] == completed["id"])
    assert expired["status"] == "expired"
    assert expired["downloadable"] is False
    assert not artifact_path.exists()


def test_transient_storage_error_moves_to_retrying_then_succeeds(
    db: tuple[Repository, Path],
    world: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _ = db
    monkeypatch.setenv("EXPORT_JOB_DIR", str(tmp_path / "job-artifacts"))
    monkeypatch.setenv("EXPORT_JOB_MAX_ATTEMPTS", "2")
    storage = FlakyReadStorage()
    storage.objects["ok-1"] = b"payload"
    service = ExportJobService.from_repository(
        repo,
        storage,
        TransferLimits(export_temp_dir=str(tmp_path / "exports")),
    )
    owner = CurrentUser(role="teacher", account="teacher-a", user_id=world["teacher"])
    job = service.store.create_job(
        owner=owner,
        scope_type="assignment",
        scope_id=world["assignment"],
        scope_name="第一次作业",
        export_type="archive",
    )
    first = service.process_one("retry-worker-1")
    assert first is not None and first["id"] == job["id"]
    assert first["status"] == "retrying"
    assert first["errorCode"] == "STORAGE_FAILED"
    with repo.session.get_bind().begin() as connection:
        connection.execute(
            update(_EXPORT_JOBS)
            .where(_EXPORT_JOBS.c.id == job["id"])
            .values(next_attempt_at=now_cn_naive() - timedelta(seconds=1))
        )
    second = service.process_one("retry-worker-2")
    assert second is not None
    assert second["status"] == "partial"  # 另一个提交记录本来就没有附件对象
    assert second["attempt"] == 2


def test_queued_job_survives_service_recreation(
    db: tuple[Repository, Path],
    storage: FakeStorageService,
    world: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _ = db
    monkeypatch.setenv("EXPORT_JOB_DIR", str(tmp_path / "job-artifacts"))
    limits = TransferLimits(export_temp_dir=str(tmp_path / "exports"))
    owner = CurrentUser(role="teacher", account="teacher-a", user_id=world["teacher"])
    first_service = ExportJobService.from_repository(repo, storage, limits)
    created = first_service.store.create_job(
        owner=owner,
        scope_type="course",
        scope_id=world["course"],
        scope_name="安全导出",
        export_type="status",
    )
    del first_service

    restarted = ExportJobService.from_repository(repo, storage, limits)
    restored = restarted.get_job(owner, created["id"])
    assert restored["status"] == "queued"
    processed = restarted.process_one("restarted-worker")
    assert processed is not None and processed["id"] == created["id"]
    assert processed["status"] == "succeeded"


def test_cleanup_loop_reclaims_without_list_polling_and_idle_ticks_are_read_only(
    db: tuple[Repository, Path],
    storage: FakeStorageService,
    world: dict[str, str],
    tmp_path: Path,
) -> None:
    repo, _ = db
    engine = repo.session.get_bind()
    service = ExportJobService(
        engine,
        storage,
        TransferLimits(export_temp_dir=str(tmp_path / "exports")),
        export_root=tmp_path / "job-artifacts",
    )
    owner = CurrentUser(role="teacher", account="teacher-a", user_id=world["teacher"])
    job_id, artifact = _create_expired_artifact(service, owner)

    # First make the job non-expired to exercise an idle coordinator tick.
    with engine.begin() as connection:
        connection.execute(
            update(_EXPORT_JOBS)
            .where(_EXPORT_JOBS.c.id == job_id)
            .values(expires_at=now_cn_naive() + timedelta(hours=1))
        )
        connection.execute(
            update(_EXPORT_DOWNLOAD_TOKENS)
            .where(_EXPORT_DOWNLOAD_TOKENS.c.job_id == job_id)
            .values(expires_at=now_cn_naive() + timedelta(hours=1))
        )
    idle_stop = threading.Event()
    idle_errors: list[BaseException] = []

    def idle_loop() -> None:
        try:
            run_cleanup_loop(service, stop=idle_stop, interval_seconds=0.05)
        except BaseException as exc:  # pragma: no cover - 仅用于失败诊断
            idle_errors.append(exc)

    idle_thread = threading.Thread(target=idle_loop)
    with _capture_statements(engine) as idle_sql:
        idle_thread.start()
        time.sleep(0.18)
        idle_stop.set()
        idle_thread.join(timeout=2)
    assert not idle_errors and not idle_thread.is_alive()
    assert idle_sql
    idle_writes = [statement for statement in idle_sql if _is_write_statement(statement)]
    assert not idle_writes, idle_writes

    # Expire it again and let the same periodic mechanism reclaim it without
    # issuing any GET /export-jobs list request.
    with engine.begin() as connection:
        connection.execute(
            update(_EXPORT_JOBS)
            .where(_EXPORT_JOBS.c.id == job_id)
            .values(expires_at=now_cn_naive() - timedelta(seconds=1))
        )
        connection.execute(
            update(_EXPORT_DOWNLOAD_TOKENS)
            .where(_EXPORT_DOWNLOAD_TOKENS.c.job_id == job_id)
            .values(expires_at=now_cn_naive() - timedelta(seconds=1))
        )

    stop = threading.Event()
    cleanup_thread = threading.Thread(
        target=run_cleanup_loop,
        kwargs={"service": service, "stop": stop, "interval_seconds": 0.05},
    )
    cleanup_thread.start()
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        current = service.store.get_job(job_id)
        assert current is not None
        if current["status"] == "expired":
            break
        time.sleep(0.02)
    stop.set()
    cleanup_thread.join(timeout=2)

    current = service.store.get_job(job_id)
    assert current is not None and current["status"] == "expired"
    assert not artifact.exists()
    with engine.connect() as connection:
        token_count = connection.scalar(
            select(_EXPORT_DOWNLOAD_TOKENS.c.token_hash).where(
                _EXPORT_DOWNLOAD_TOKENS.c.job_id == job_id
            )
        )
    assert token_count is None


def test_concurrent_cleanup_is_idempotent_and_no_due_rows_are_read_only(
    db: tuple[Repository, Path],
    storage: FakeStorageService,
    world: dict[str, str],
    tmp_path: Path,
) -> None:
    repo, _ = db
    engine = repo.session.get_bind()
    service = ExportJobService(
        engine,
        storage,
        TransferLimits(export_temp_dir=str(tmp_path / "exports")),
        export_root=tmp_path / "job-artifacts",
    )
    owner = CurrentUser(role="teacher", account="teacher-a", user_id=world["teacher"])
    job_id, artifact = _create_expired_artifact(service, owner)
    barrier = threading.Barrier(8)
    cleaned: list[int] = []
    errors: list[BaseException] = []

    def cleanup() -> None:
        try:
            barrier.wait(timeout=3)
            cleaned.append(service.cleanup_expired())
        except BaseException as exc:  # pragma: no cover - 仅用于失败诊断
            errors.append(exc)

    threads = [threading.Thread(target=cleanup) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert not errors
    assert sum(cleaned) == 1
    assert not artifact.exists()
    current = service.store.get_job(job_id)
    assert current is not None and current["status"] == "expired"

    with _capture_statements(engine) as idle_sql:
        assert [service.cleanup_expired() for _ in range(4)] == [0, 0, 0, 0]
    assert idle_sql
    assert not any(_is_write_statement(statement) for statement in idle_sql)


def test_inline_cleanup_coordinator_starts_once_per_engine(
    db: tuple[Repository, Path],
    storage: FakeStorageService,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _ = db
    engine = repo.session.get_bind()
    limits = TransferLimits(export_temp_dir=str(tmp_path / "exports"))
    started = threading.Event()
    release = threading.Event()
    calls: list[Any] = []

    def fake_cleanup_forever(engine_arg: Any, storage_arg: Any, limits_arg: Any) -> None:
        calls.append((engine_arg, storage_arg, limits_arg))
        started.set()
        release.wait(timeout=2)

    monkeypatch.setattr(
        export_job_service_module,
        "_run_inline_cleanup_forever",
        fake_cleanup_forever,
    )
    assert export_job_service_module._start_inline_cleanup(engine, storage, limits)
    assert started.wait(timeout=2)
    assert not export_job_service_module._start_inline_cleanup(engine, storage, limits)
    release.set()
    deadline = time.monotonic() + 2
    while len(calls) != 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(calls) == 1
