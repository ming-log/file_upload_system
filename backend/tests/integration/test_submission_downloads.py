"""一次性作业附件下载：凭据、权限、原子核销与流式响应回归。"""

from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from app.adapters.storage_service import FakeStorageService, LocalDiskStorageService
from app.api.deps import CurrentUser, get_repository, get_storage_service, now_provider
from app.db import Base, create_db_engine, create_session_factory
from app.main import create_app
from app.models import SubmissionDownloadToken
from app.repository import Repository
from app.services.auth_service import AuthService
from app.services.maintenance_service import MaintenanceQueue, run_inventory
from app.services.password_service import hash_password
from app.services.submission_download_service import (
    SubmissionDownloadError,
    cleanup_expired_download_tokens,
    create_download_token,
    resolve_download_token,
)

NOW = datetime(2026, 12, 15, 2, 0, tzinfo=timezone.utc)
PASSWORD = "download-password"


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "downloads.db"


@pytest.fixture()
def repo(db_path: Path) -> Iterator[Repository]:
    engine = create_db_engine(f"sqlite+pysqlite:///{db_path}")
    Base.metadata.create_all(engine)
    session = create_session_factory(engine)()
    try:
        yield Repository(session)
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def world(repo: Repository) -> dict[str, str]:
    with repo.transaction():
        teacher = repo.create_user(
            role="teacher",
            account="teacher-download",
            name="教师",
            email="teacher@example.com",
            password=hash_password(PASSWORD),
        )
        other_teacher = repo.create_user(
            role="teacher",
            account="teacher-other",
            name="其他教师",
            email="other@example.com",
            password=hash_password(PASSWORD),
        )
        clazz = repo.create_class(
            school="下载测试大学", grade="2026", major="软件工程", teacher_id=teacher.id
        )
        other_class = repo.create_class(
            school="下载测试大学", grade="2026", major="计算机", teacher_id=other_teacher.id
        )
        course = repo.create_course(
            semester="2026 秋",
            name="附件下载",
            class_id=clazz.id,
            teacher_id=teacher.id,
        )
        assignment = repo.create_assignment(
            title="单附件下载",
            content="",
            course_id=course.id,
            allowed_extensions=[".pdf"],
            max_file_size_mb=5,
            deadline=datetime(2029, 1, 1, 10, 0),
        )
        student = repo.create_user(
            role="student",
            account="S-DOWNLOAD",
            name="学生",
            email="student@example.com",
            password=hash_password(PASSWORD),
            student_id="S-DOWNLOAD",
            class_id=clazz.id,
        )
        student.email_verified = True
        peer = repo.create_user(
            role="student",
            account="S-PEER",
            name="同学",
            email="peer@example.com",
            password=hash_password(PASSWORD),
            student_id="S-PEER",
            class_id=clazz.id,
        )
        peer.email_verified = True
        submission = repo.create_submission(
            student_id=student.id,
            assignment_id=assignment.id,
            files=[
                {
                    "name": "作业 一.pdf",
                    "size": 13,
                    "type": ".pdf",
                    "storageId": "student/object.pdf",
                }
            ],
            comment="",
            submitted_at=datetime(2026, 12, 1, 10, 0),
        )
        peer_submission = repo.create_submission(
            student_id=peer.id,
            assignment_id=assignment.id,
            files=[
                {
                    "name": "peer.pdf",
                    "size": 4,
                    "type": ".pdf",
                    "storageId": "peer/object.pdf",
                }
            ],
            comment="",
            submitted_at=datetime(2026, 12, 2, 10, 0),
        )
    return {
        "teacher": teacher.id,
        "other_teacher": other_teacher.id,
        "class": clazz.id,
        "other_class": other_class.id,
        "course": course.id,
        "assignment": assignment.id,
        "student": student.id,
        "peer": peer.id,
        "submission": submission.id,
        "peer_submission": peer_submission.id,
    }


@pytest.fixture()
def storage() -> FakeStorageService:
    service = FakeStorageService()
    service.objects["student/object.pdf"] = b"download-body"
    service.objects["peer/object.pdf"] = b"peer"
    return service


@pytest.fixture()
def client(
    repo: Repository,
    storage: FakeStorageService,
) -> Iterator[TestClient]:
    app = create_app()
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_storage_service] = lambda: storage
    app.dependency_overrides[now_provider] = lambda: NOW
    with TestClient(app) as test_client:
        yield test_client


def _headers(repo: Repository, student_id: str = "S-DOWNLOAD") -> dict[str, str]:
    result = AuthService(repo).login_student(
        "下载测试大学", student_id, PASSWORD, NOW
    )
    assert result.ok and result.token
    return {"Authorization": f"Bearer {result.token}"}


def _issue(
    client: TestClient,
    repo: Repository,
    submission_id: str,
    storage_id: str,
    *,
    student_id: str = "S-DOWNLOAD",
):
    return client.post(
        f"/submissions/{submission_id}/file/download-token",
        headers=_headers(repo, student_id),
        json={"storageId": storage_id},
    )


def test_native_download_is_streamed_one_time_and_old_get_stays_compatible(
    client: TestClient,
    repo: Repository,
    world: dict[str, str],
) -> None:
    issued = _issue(
        client, repo, world["submission"], "student/object.pdf"
    )
    assert issued.status_code == 200, issued.text
    assert issued.headers["cache-control"] == "no-store"
    payload = issued.json()
    assert payload["url"].startswith("/api/submission-downloads/")
    assert payload["expiresAt"].endswith("+08:00")
    assert len(payload["url"].rsplit("/", 1)[-1]) == 43
    url = payload["url"].removeprefix("/api")

    # HEAD validates without consuming; Range is deliberately ignored.
    head = client.head(url)
    assert head.status_code == 200
    assert head.headers["content-length"] == "13"
    assert "attachment" in head.headers["content-disposition"]
    ranged = client.get(url, headers={"Range": "bytes=0-1"})
    assert ranged.status_code == 200
    assert ranged.content == b"download-body"
    assert ranged.headers["content-length"] == "13"
    assert ranged.headers["cache-control"] == "private, no-store"
    assert ranged.headers["x-content-type-options"] == "nosniff"
    assert ranged.headers["referrer-policy"] == "no-referrer"
    assert ranged.headers["accept-ranges"] == "none"
    assert "filename*=UTF-8''" in ranged.headers["content-disposition"]
    assert "作业 一.pdf" in unquote(ranged.headers["content-disposition"])

    reused = client.get(url)
    assert reused.status_code == 410
    assert reused.headers["content-type"].startswith("application/json")
    assert "content-disposition" not in reused.headers
    assert reused.json()["detail"]["error_code"] == "SUBMISSION_DOWNLOAD_USED"

    legacy = client.get(
        f"/submissions/{world['submission']}/file",
        headers=_headers(repo),
        params={"storageId": "student/object.pdf"},
    )
    assert legacy.status_code == 200
    assert legacy.content == b"download-body"


def test_issuance_requires_exact_attachment_in_the_authorized_submission(
    client: TestClient,
    repo: Repository,
    world: dict[str, str],
) -> None:
    missing = _issue(client, repo, world["submission"], "missing.pdf")
    assert missing.status_code == 404
    assert "content-disposition" not in missing.headers
    assert missing.json()["detail"]["error_code"] == "SUBMISSION_DOWNLOAD_FILE_NOT_FOUND"

    # A storage id from another accessible submission is still not part of this one.
    foreign = _issue(
        client, repo, world["submission"], "peer/object.pdf"
    )
    assert foreign.status_code == 404
    assert "content-disposition" not in foreign.headers


def test_redemption_rechecks_current_course_membership_and_credential_change(
    client: TestClient,
    repo: Repository,
    world: dict[str, str],
) -> None:
    issued = _issue(client, repo, world["submission"], "student/object.pdf")
    url = issued.json()["url"].removeprefix("/api")

    with repo.transaction():
        student = repo.get_user(world["student"])
        assert student is not None
        student.class_id = world["other_class"]

    denied = client.get(url)
    assert denied.status_code == 403
    assert "content-disposition" not in denied.headers
    assert denied.json()["detail"]["error_code"] == "FORBIDDEN"

    # Restore the class and prove a password change also invalidates the snapshot.
    with repo.transaction():
        student = repo.get_user(world["student"])
        assert student is not None
        student.class_id = world["class"]
    second = _issue(client, repo, world["submission"], "student/object.pdf").json()
    with repo.transaction():
        student = repo.get_user(world["student"])
        assert student is not None
        student.password = hash_password("changed-password")
    changed = client.get(second["url"].removeprefix("/api"))
    assert changed.status_code == 403
    assert changed.json()["detail"]["error_code"] == "SUBMISSION_DOWNLOAD_FORBIDDEN"


def test_expired_tokens_return_json_410_and_cleanup_removes_them_batchwise(
    client: TestClient,
    repo: Repository,
    world: dict[str, str],
) -> None:
    issued = _issue(client, repo, world["submission"], "student/object.pdf").json()
    token_hash = __import__("hashlib").sha256(
        issued["url"].rsplit("/", 1)[-1].encode("utf-8")
    ).hexdigest()
    with repo.transaction():
        row = repo.session.get(SubmissionDownloadToken, token_hash)
        assert row is not None
        row.expires_at = NOW.replace(tzinfo=None) - timedelta(seconds=1)
    expired = client.get(issued["url"].removeprefix("/api"))
    assert expired.status_code == 410
    assert "content-disposition" not in expired.headers
    assert expired.json()["detail"]["error_code"] == "SUBMISSION_DOWNLOAD_EXPIRED"

    with repo.transaction():
        repo.session.add(
            SubmissionDownloadToken(
                token_hash="a" * 64,
                owner_id=world["student"],
                session_id="expired-session",
                auth_snapshot="b" * 64,
                submission_id=world["submission"],
                storage_id="student/object.pdf",
                created_at=NOW.replace(tzinfo=None) - timedelta(minutes=5),
                expires_at=NOW.replace(tzinfo=None) - timedelta(minutes=1),
                used_at=None,
            )
        )
    assert cleanup_expired_download_tokens(repo, now=NOW, batch_size=1) == 2
    with repo.session.no_autoflush:
        assert repo.session.query(SubmissionDownloadToken).count() == 0


def test_concurrent_redemption_allows_exactly_one_winner(
    repo: Repository,
    db_path: Path,
    world: dict[str, str],
) -> None:
    login = AuthService(repo).login_student(
        "下载测试大学", "S-DOWNLOAD", PASSWORD, NOW
    )
    assert login.ok and login.token
    verified = AuthService(repo).verify_token(login.token, NOW)
    assert verified.session_id
    current = CurrentUser(
        role="student",
        account="S-DOWNLOAD",
        user_id=world["student"],
        email_verified=True,
        session_id=verified.session_id,
    )
    raw_token, _ = create_download_token(
        repo,
        current,
        world["submission"],
        "student/object.pdf",
        now=NOW,
    )

    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    lock = threading.Lock()

    def redeem() -> None:
        engine = create_db_engine(f"sqlite+pysqlite:///{db_path}")
        session = create_session_factory(engine)()
        local_repo = Repository(session)
        try:
            barrier.wait()
            resolve_download_token(local_repo, raw_token, now=NOW)
            outcome = "ok"
        except SubmissionDownloadError as exc:
            outcome = str(exc.status_code)
        except Exception as exc:  # pragma: no cover - assertion message aid
            outcome = type(exc).__name__
        finally:
            session.close()
            engine.dispose()
        with lock:
            outcomes.append(outcome)

    threads = [threading.Thread(target=redeem) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert sorted(outcomes) == ["410", "ok"]

def test_native_download_never_falls_back_to_full_object_load(
    client: TestClient,
    repo: Repository,
    world: dict[str, str],
) -> None:
    issued = _issue(client, repo, world["submission"], "student/object.pdf")
    assert issued.status_code == 200, issued.text
    url = issued.json()["url"].removeprefix("/api")

    class LoadOnlyStorage:
        def __init__(self) -> None:
            self.load_calls = 0

        def load(self, storage_id: str) -> bytes:
            self.load_calls += 1
            return b"must-not-be-read"

    load_only = LoadOnlyStorage()
    client.app.dependency_overrides[get_storage_service] = lambda: load_only
    failed = client.get(url)
    assert failed.status_code == 502
    assert failed.headers["content-type"].startswith("application/json")
    assert "content-disposition" not in failed.headers
    assert load_only.load_calls == 0

def test_zero_byte_attachment_returns_200_with_trusted_zero_length(
    client: TestClient,
    repo: Repository,
    storage: FakeStorageService,
    world: dict[str, str],
) -> None:
    storage.objects["student/zero.pdf"] = b""
    with repo.transaction():
        submission = repo.get_submission(world["submission"])
        assert submission is not None
        submission.files = [
            {
                "name": "zero.pdf",
                "size": 0,
                "type": ".pdf",
                "storageId": "student/zero.pdf",
            }
        ]
    issued = _issue(client, repo, world["submission"], "student/zero.pdf")
    assert issued.status_code == 200, issued.text
    downloaded = client.get(issued.json()["url"].removeprefix("/api"))
    assert downloaded.status_code == 200
    assert downloaded.content == b""
    assert downloaded.headers["content-length"] == "0"

def test_upload_then_native_download_preserves_bytes_and_sha256(
    client: TestClient,
    repo: Repository,
    world: dict[str, str],
) -> None:
    content = ("作业附件-中文内容-" * 20_000).encode("utf-8")
    uploaded = client.post(
        f"/assignments/{world['assignment']}/submissions",
        headers=_headers(repo),
        files={"files": ("往返校验.pdf", content, "application/pdf")},
        data={"comment": "round trip"},
    )
    assert uploaded.status_code == 200, uploaded.text
    storage_id = uploaded.json()["files"][0]["storageId"]

    issued = _issue(client, repo, world["submission"], storage_id)
    assert issued.status_code == 200, issued.text
    downloaded = client.get(issued.json()["url"].removeprefix("/api"))
    assert downloaded.status_code == 200
    assert downloaded.content == content
    assert hashlib.sha256(downloaded.content).hexdigest() == hashlib.sha256(content).hexdigest()

def test_existing_execute_maintenance_flow_purges_expired_tokens(
    repo: Repository,
    tmp_path: Path,
    world: dict[str, str],
) -> None:
    with repo.transaction():
        repo.session.add(
            SubmissionDownloadToken(
                token_hash="c" * 64,
                owner_id=world["student"],
                session_id="expired-session",
                auth_snapshot="d" * 64,
                submission_id=world["submission"],
                storage_id="student/object.pdf",
                created_at=datetime(2020, 1, 1, 0, 0),
                expires_at=datetime(2020, 1, 1, 0, 1),
                used_at=None,
            )
        )
    localStorage = LocalDiskStorageService(str(tmp_path / "maintenance-storage"))
    report = run_inventory(
        repository=repo,
        storage=localStorage,
        queue=MaintenanceQueue(tmp_path / "maintenance.sqlite3"),
        execute=True,
        confirm_delete=True,
        now=time.time(),
        limit=10,
    )
    assert report.download_tokens_purged == 1
