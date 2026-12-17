"""Assignment archive API, authorization and legacy-bypass regression tests."""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.adapters.storage_service import FakeStorageService
from app.api.deps import get_repository, get_storage_service, now_provider
from app.api.routes.export_jobs import get_transfer_limits
from app.db import Base, create_db_engine, create_session_factory
from app.main import create_app
from app.models import (
    ArchiveCleanupItem,
    ArchiveDownloadToken,
    AssignmentArchive,
    Submission,
)
from app.repository import Repository
from app.services.auth_service import AuthService
from app.services.export_job_service import ExportJobService
from app.services.password_service import hash_password
from app.services.transfer_service import TransferLimits

PASSWORD = "archive-password"
UTC_NOW = datetime(2026, 12, 15, 4, 0, tzinfo=timezone.utc)
CN_NOW = UTC_NOW.replace(tzinfo=None) + timedelta(hours=8)


@pytest.fixture()
def db(tmp_path: Path) -> Iterator[tuple[Repository, Path]]:
    path = tmp_path / "archives.db"
    engine = create_db_engine(f"sqlite+pysqlite:///{path}")
    Base.metadata.create_all(engine)
    session = create_session_factory(engine)()
    try:
        yield Repository(session), path
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def repo(db: tuple[Repository, Path]) -> Repository:
    return db[0]


@pytest.fixture()
def world(db: tuple[Repository, Path]) -> dict[str, str]:
    repo, _ = db
    with repo.transaction():
        admin = repo.create_user(
            role="admin",
            account="archive-admin",
            name="归档管理员",
            email="admin@example.com",
            password=hash_password(PASSWORD),
        )
        teacher = repo.create_user(
            role="teacher",
            account="archive-teacher",
            name="归档教师",
            email="teacher@example.com",
            password=hash_password(PASSWORD),
        )
        teacher_b = repo.create_user(
            role="teacher",
            account="archive-other-teacher",
            name="其他教师",
            email="other@example.com",
            password=hash_password(PASSWORD),
        )
        clazz = repo.create_class(
            school="归档测试大学",
            grade="2026",
            major="软件工程",
            teacher_id=teacher.id,
        )
        other_class = repo.create_class(
            school="归档测试大学",
            grade="2026",
            major="计算机",
            teacher_id=teacher_b.id,
        )
        course = repo.create_course(
            semester="2026 秋",
            name="归档课程",
            class_id=clazz.id,
            teacher_id=teacher.id,
        )
        other_course = repo.create_course(
            semester="2026 秋",
            name="其他课程",
            class_id=other_class.id,
            teacher_id=teacher_b.id,
        )
        assignment = repo.create_assignment(
            title="归档作业",
            content="说明",
            course_id=course.id,
            allowed_extensions=[".pdf"],
            max_file_size_mb=5,
            deadline=CN_NOW - timedelta(hours=1),
        )
        future_assignment = repo.create_assignment(
            title="未截止作业",
            content="说明",
            course_id=course.id,
            allowed_extensions=[".pdf"],
            max_file_size_mb=5,
            deadline=CN_NOW + timedelta(days=10),
        )
        other_assignment = repo.create_assignment(
            title="历史未归档作业",
            content="说明",
            course_id=other_course.id,
            allowed_extensions=[".pdf"],
            max_file_size_mb=5,
            deadline=CN_NOW - timedelta(days=2),
        )
        student = repo.create_user(
            role="student",
            account="ARCH-S001",
            name="归档学生",
            email="student@example.com",
            password=hash_password(PASSWORD),
            student_id="ARCH-S001",
            class_id=clazz.id,
        )
        student.email_verified = True
        submission = repo.create_submission(
            student_id=student.id,
            assignment_id=assignment.id,
            files=[
                {
                    "name": "正式作业.pdf",
                    "size": 23,
                    "type": ".pdf",
                    "storageId": "archive-original",
                }
            ],
            comment="首版",
            submitted_at=CN_NOW - timedelta(days=1),
        )
        repo.create_submission(
            student_id=student.id,
            assignment_id=future_assignment.id,
            files=[
                {
                    "name": "未截止.pdf",
                    "size": 11,
                    "type": ".pdf",
                    "storageId": "future-original",
                }
            ],
            comment="未来作业",
            submitted_at=CN_NOW - timedelta(hours=2),
        )
    return {
        "admin": admin.id,
        "teacher": teacher.id,
        "teacher_b": teacher_b.id,
        "other_course": other_course.id,
        "other_assignment": other_assignment.id,
        "class": clazz.id,
        "other_class": other_class.id,
        "course": course.id,
        "assignment": assignment.id,
        "future_assignment": future_assignment.id,
        "student": student.id,
        "submission": submission.id,
    }


@pytest.fixture()
def storage() -> FakeStorageService:
    service = FakeStorageService()
    service.objects["archive-original"] = b"original-archive-payload"
    service.objects["future-original"] = b"future-data"
    service.objects["ready-archive"] = b"PK-ready-archive"
    return service


@pytest.fixture()
def clock() -> dict[str, datetime]:
    return {"now": UTC_NOW}


@pytest.fixture()
def client(
    db: tuple[Repository, Path],
    storage: FakeStorageService,
    clock: dict[str, datetime],
    tmp_path: Path,
) -> Iterator[TestClient]:
    repo, _ = db
    app = create_app()
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_storage_service] = lambda: storage
    app.dependency_overrides[now_provider] = lambda: clock["now"]
    app.dependency_overrides[get_transfer_limits] = lambda: TransferLimits(
        export_temp_dir=str(tmp_path / "exports"),
        export_max_bytes=8 * 1024 * 1024,
        export_timeout_seconds=30,
    )
    with TestClient(app) as test_client:
        yield test_client


def _headers(repo: Repository, account: str, now: datetime = UTC_NOW) -> dict[str, str]:
    login = AuthService(repo).login(account, PASSWORD, now)
    assert login.ok and login.token
    return {"Authorization": f"Bearer {login.token}"}


def _student_headers(repo: Repository, now: datetime = UTC_NOW) -> dict[str, str]:
    login = AuthService(repo).login_student("归档测试大学", "ARCH-S001", PASSWORD, now)
    assert login.ok and login.token
    return {"Authorization": f"Bearer {login.token}"}


def _add_archive(
    repo: Repository,
    world: dict[str, str],
    *,
    status: str = "ready",
    archived_at: datetime | None = None,
    expires_at: datetime | None = None,
    cleanup_status: str = "completed",
    storage_id: str | None = "ready-archive",
    assignment_id: str | None = None,
) -> AssignmentArchive:
    assignment = repo.get_assignment(assignment_id or world["assignment"])
    course = repo.get_course(assignment.course_id)
    teacher = repo.get_user(course.teacher_id)
    assert assignment is not None and course is not None and teacher is not None
    archive = AssignmentArchive(
        id=f"a{abs(hash((assignment.id, status, storage_id))) & 0xFFFFFFFF:08x}"[:32],
        assignment_id=assignment.id,
        course_id=course.id,
        teacher_id=course.teacher_id,
        status=status,
        progress=100 if status in {"ready", "deleting", "deleted"} else 35,
        assignment_title=assignment.title,
        course_name=course.name,
        teacher_name=teacher.name or teacher.account,
        storage_id=storage_id,
        filename="归档课程_归档作业_20261215_arch.zip",
        sha256="a" * 64 if archived_at is not None else None,
        archive_size=17 if archived_at is not None else None,
        original_size=23,
        file_count=1,
        archived_at=archived_at,
        teacher_expires_at=expires_at,
        cleanup_status=cleanup_status,
        snapshot_json=json.dumps({"assignmentId": assignment.id}),
        created_at=CN_NOW - timedelta(hours=1),
        updated_at=CN_NOW - timedelta(hours=1),
    )
    with repo.transaction():
        repo.session.add(archive)
    return archive


def _ready_archive(
    repo: Repository,
    world: dict[str, str],
    *,
    assignment_id: str | None = None,
) -> AssignmentArchive:
    return _add_archive(
        repo,
        world,
        archived_at=CN_NOW,
        expires_at=CN_NOW + timedelta(hours=168),
        assignment_id=assignment_id,
    )


def test_status_contract_roles_and_admin_listing(
    client: TestClient,
    repo: Repository,
    world: dict[str, str],
) -> None:
    archive = _ready_archive(repo, world)
    teacher = client.get(
        f"/assignments/{world['assignment']}/archive",
        headers=_headers(repo, "archive-teacher"),
    )
    assert teacher.status_code == 200, teacher.text
    payload = teacher.json()["archive"]
    assert payload["id"] == archive.id
    assert payload["assignmentId"] == world["assignment"]
    assert payload["status"] == "ready"
    assert payload["progress"] == 100
    assert payload["canDownload"] is True
    assert payload["archivedAt"].endswith("+08:00")
    assert payload["teacherExpiresAt"].endswith("+08:00")

    student = client.get(
        f"/assignments/{world['assignment']}/archive",
        headers=_student_headers(repo),
    )
    assert student.status_code == 200
    assert student.json()["archive"]["canDownload"] is False

    forbidden = client.get(
        f"/assignments/{world['assignment']}/archive",
        headers=_headers(repo, "archive-other-teacher"),
    )
    assert forbidden.status_code == 403

    listed = client.get(
        "/admin/archives",
        params={"page": 1, "pageSize": 1, "q": "归档课程", "status": "ready"},
        headers=_headers(repo, "archive-admin"),
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["canDownload"] is True
    assert "storageId" not in listed.json()["items"][0]


def test_true_teacher_only_and_exact_expiry_boundary(
    client: TestClient,
    repo: Repository,
    world: dict[str, str],
    clock: dict[str, datetime],
) -> None:
    expires_cn = CN_NOW + timedelta(hours=168)
    expires_utc = expires_cn.replace(tzinfo=timezone.utc) - timedelta(hours=8)
    _add_archive(
        repo,
        world,
        archived_at=CN_NOW,
        expires_at=expires_cn,
    )
    clock["now"] = expires_utc - timedelta(seconds=2)
    teacher_headers = _headers(repo, "archive-teacher", clock["now"])
    issued = client.post(
        f"/archives/{repo.get_archive_by_assignment(world['assignment']).id}/download-token",
        headers=teacher_headers,
    )
    assert issued.status_code == 200, issued.text
    clock["now"] = expires_utc - timedelta(seconds=1)
    allowed = client.get(issued.json()["url"].removeprefix("/api"))
    assert allowed.status_code == 200
    assert allowed.content == b"PK-ready-archive"
    assert allowed.headers["cache-control"] == "private, no-store"

    clock["now"] = expires_utc - timedelta(seconds=1)
    exact_headers = _headers(repo, "archive-teacher", clock["now"])
    exact_token = client.post(
        f"/archives/{repo.get_archive_by_assignment(world['assignment']).id}/download-token",
        headers=exact_headers,
    )
    assert exact_token.status_code == 200
    clock["now"] = expires_utc
    denied = client.get(exact_token.json()["url"].removeprefix("/api"))
    assert denied.status_code == 410
    assert denied.json()["detail"]["error_code"] in {
        "ARCHIVE_DOWNLOAD_EXPIRED",
        "ARCHIVE_TEACHER_EXPIRED",
    }

    admin_token = client.post(
        f"/archives/{repo.get_archive_by_assignment(world['assignment']).id}/download-token",
        headers=_headers(repo, "archive-admin", clock["now"]),
    )
    assert admin_token.status_code == 200, admin_token.text
    admin_download = client.get(admin_token.json()["url"].removeprefix("/api"))
    assert admin_download.status_code == 200
    assert admin_download.content == b"PK-ready-archive"


def test_teacher_transfer_revokes_old_link_and_new_teacher_inherits_window(
    client: TestClient,
    repo: Repository,
    world: dict[str, str],
) -> None:
    archive = _ready_archive(repo, world)
    old_headers = _headers(repo, "archive-teacher")
    issued = client.post(
        f"/archives/{archive.id}/download-token", headers=old_headers
    )
    assert issued.status_code == 200

    with repo.transaction():
        course = repo.get_course(world["course"])
        assert course is not None
        course.teacher_id = world["teacher_b"]
    changed = client.get(issued.json()["url"].removeprefix("/api"))
    assert changed.status_code == 403
    assert changed.json()["detail"]["error_code"] == "ARCHIVE_FORBIDDEN"

    new_teacher = client.post(
        f"/archives/{archive.id}/download-token",
        headers=_headers(repo, "archive-other-teacher"),
    )
    assert new_teacher.status_code == 200, new_teacher.text
    downloaded = client.get(new_teacher.json()["url"].removeprefix("/api"))
    assert downloaded.status_code == 200
    assert downloaded.content == b"PK-ready-archive"


def test_student_cannot_request_archive_and_token_is_one_time(
    client: TestClient,
    repo: Repository,
    world: dict[str, str],
) -> None:
    archive = _ready_archive(repo, world)
    student = client.post(
        f"/archives/{archive.id}/download-token",
        headers=_student_headers(repo),
    )
    assert student.status_code == 403

    issued = client.post(
        f"/archives/{archive.id}/download-token",
        headers=_headers(repo, "archive-admin"),
    )
    assert issued.status_code == 200
    url = issued.json()["url"].removeprefix("/api")
    assert len(issued.json()["url"].rsplit("/", 1)[-1]) == 43
    assert client.head(url).status_code == 200
    assert client.get(url).status_code == 200
    reused = client.get(url)
    assert reused.status_code == 410
    assert reused.json()["detail"]["error_code"] == "ARCHIVE_DOWNLOAD_USED"
    assert repo.session.query(ArchiveDownloadToken).count() == 1
    lease = repo.session.query(ArchiveDownloadToken).one()
    assert lease.started_at is not None
    assert lease.completed_at is not None
    assert lease.lease_expires_at is None


def test_admin_retry_delete_and_historical_queue(
    client: TestClient,
    repo: Repository,
    world: dict[str, str],
) -> None:
    admin_headers = _headers(repo, "archive-admin")
    failed = _add_archive(
        repo,
        world,
        status="failed",
        archived_at=None,
        expires_at=None,
        cleanup_status="failed",
        storage_id=None,
    )
    retried = client.post(f"/admin/archives/{failed.id}/retry", headers=admin_headers)
    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "queued"
    assert retried.json()["errorMessage"] is None

    ready = _ready_archive(repo, world, assignment_id=world["future_assignment"])
    removed = client.delete(f"/admin/archives/{ready.id}", headers=admin_headers)
    assert removed.status_code == 200, removed.text
    assert removed.json()["status"] == "deleting"
    assert removed.json()["canDownload"] is False
    with repo.session.no_autoflush:
        row = repo.get_archive(ready.id)
        assert row is not None
        assert row.deleted_by == world["admin"]
        assert row.deleted_at is None

    preview = client.get("/admin/archives/eligible", headers=admin_headers)
    assert preview.status_code == 200
    ids = {item["assignmentId"] for item in preview.json()["items"]}
    assert world["other_assignment"] in ids
    assert world["assignment"] not in ids
    assert world["future_assignment"] not in ids
    entry = next(item for item in preview.json()["items"] if item["assignmentId"] == world["other_assignment"])
    assert entry["deadline"].endswith("+08:00")

    queued = client.post(
        f"/admin/assignments/{world['other_assignment']}/archive",
        headers=admin_headers,
    )
    assert queued.status_code == 200, queued.text
    assert queued.json()["status"] == "queued"
    duplicate = client.post(
        f"/admin/assignments/{world['other_assignment']}/archive",
        headers=admin_headers,
    )
    assert duplicate.status_code == 409


def test_admin_delete_wakes_inline_worker_after_commit(
    client: TestClient,
    repo: Repository,
    world: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import archive_worker

    ready = _ready_archive(repo, world, assignment_id=world["future_assignment"])
    notified: list[bool] = []
    monkeypatch.setattr(
        archive_worker,
        "notify_inline_worker",
        lambda: notified.append(True),
    )

    removed = client.delete(
        f"/admin/archives/{ready.id}",
        headers=_headers(repo, "archive-admin"),
    )
    assert removed.status_code == 200, removed.text
    assert notified == [True]
    with repo.session.no_autoflush:
        row = repo.get_archive(ready.id)
        assert row is not None and row.status == "deleting"


def test_delete_rejects_nonpublished_or_nonready_archives(
    client: TestClient,
    repo: Repository,
    world: dict[str, str],
) -> None:
    admin_headers = _headers(repo, "archive-admin")
    cases = [
        ("queued", None, "pending", None),
        ("running", None, "pending", None),
        ("failed", None, "failed", None),
        ("ready", None, "completed", "ready-archive"),
    ]
    for index, (status, archived_at, cleanup_status, storage_id) in enumerate(cases):
        with repo.transaction():
            assignment = repo.create_assignment(
                title=f"删除拒绝 {index}",
                course_id=world["course"],
                allowed_extensions=[".pdf"],
                max_file_size_mb=5,
                deadline=CN_NOW - timedelta(days=1),
            )
        archive = _add_archive(
            repo,
            world,
            status=status,
            archived_at=archived_at,
            expires_at=None,
            cleanup_status=cleanup_status,
            storage_id=storage_id,
            assignment_id=assignment.id,
        )
        before = repo.get_archive(archive.id)
        assert before is not None
        original_updated_at = before.updated_at
        response = client.delete(
            f"/admin/archives/{archive.id}", headers=admin_headers
        )
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["error_code"] == "ARCHIVE_NOT_READY_FOR_DELETE"
        with repo.session.no_autoflush:
            unchanged = repo.get_archive(archive.id)
            assert unchanged is not None
            assert unchanged.status == status
            assert unchanged.deleted_by is None
            assert unchanged.deleted_at is None
            assert unchanged.deletion_next_attempt_at is None
            assert unchanged.updated_at == original_updated_at


def test_delete_is_idempotent_and_preserves_original_audit(
    client: TestClient,
    repo: Repository,
    world: dict[str, str],
) -> None:
    with repo.transaction():
        second_admin = repo.create_user(
            role="admin",
            account="archive-admin-2",
            name="第二管理员",
            email="admin2@example.com",
            password=hash_password(PASSWORD),
        )
        assignment = repo.create_assignment(
            title="幂等删除",
            course_id=world["course"],
            allowed_extensions=[".pdf"],
            max_file_size_mb=5,
            deadline=CN_NOW - timedelta(days=1),
        )
    archive = _add_archive(
        repo,
        world,
        status="ready",
        archived_at=CN_NOW,
        expires_at=CN_NOW + timedelta(hours=168),
        assignment_id=assignment.id,
    )
    first = client.delete(
        f"/admin/archives/{archive.id}",
        headers=_headers(repo, "archive-admin"),
    )
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "deleting"
    with repo.session.no_autoflush:
        started = repo.get_archive(archive.id)
        assert started is not None
        original_operator = started.deleted_by
        original_updated_at = started.updated_at
        assert original_operator == world["admin"]
        assert started.deleted_at is None

    second = client.delete(
        f"/admin/archives/{archive.id}",
        headers=_headers(repo, second_admin.account),
    )
    assert second.status_code == 200, second.text
    assert second.json()["status"] == "deleting"
    with repo.session.no_autoflush:
        unchanged = repo.get_archive(archive.id)
        assert unchanged is not None
        assert unchanged.deleted_by == original_operator
        assert unchanged.deleted_at is None
        assert unchanged.updated_at == original_updated_at

    completed_at = CN_NOW + timedelta(minutes=5)
    with repo.transaction():
        completed = repo.get_archive(archive.id)
        assert completed is not None
        completed.status = "deleted"
        completed.deleted_at = completed_at
        completed.deletion_next_attempt_at = None
        completed.updated_at = completed_at
    third = client.delete(
        f"/admin/archives/{archive.id}",
        headers=_headers(repo, "archive-admin"),
    )
    assert third.status_code == 200, third.text
    assert third.json()["status"] == "deleted"
    with repo.session.no_autoflush:
        tombstone = repo.get_archive(archive.id)
        assert tombstone is not None
        assert tombstone.deleted_by == original_operator
        assert tombstone.deleted_at == completed_at
        assert tombstone.updated_at == completed_at


def test_legacy_attachment_export_and_submission_bypasses_are_closed(
    client: TestClient,
    repo: Repository,
    world: dict[str, str],
) -> None:
    archive = _ready_archive(repo, world)
    teacher_headers = _headers(repo, "archive-teacher")
    student_headers = _student_headers(repo)

    legacy_attachment = client.get(
        f"/submissions/{world['submission']}/file",
        params={"storageId": "archive-original"},
        headers=teacher_headers,
    )
    assert legacy_attachment.status_code == 410
    assert legacy_attachment.json()["detail"]["error_code"] == "ASSIGNMENT_ARCHIVED"

    token = client.post(
        f"/submissions/{world['submission']}/file/download-token",
        headers=student_headers,
        json={"storageId": "archive-original"},
    )
    assert token.status_code == 410
    assert token.json()["detail"]["error_code"] == "ASSIGNMENT_ARCHIVED"

    assignment_export = client.get(
        f"/assignments/{world['assignment']}/submissions/export",
        headers=teacher_headers,
    )
    assert assignment_export.status_code == 410
    assert assignment_export.json()["detail"]["error_code"] == "ASSIGNMENT_ARCHIVED"

    async_export = client.post(
        "/export-jobs",
        headers=teacher_headers,
        json={
            "scopeType": "assignment",
            "scopeId": world["assignment"],
            "exportType": "archive",
        },
    )
    assert async_export.status_code == 410
    assert async_export.json()["detail"]["error_code"] == "EXPORT_ARCHIVE_SUPERSEDED"

    course_export = client.get(
        f"/courses/{world['course']}/submissions/export",
        headers=teacher_headers,
    )
    assert course_export.status_code == 200, course_export.text
    with zipfile.ZipFile(io.BytesIO(course_export.content)) as package:
        names = package.namelist()
        archived_manifest = next(
            name for name in names if name.endswith("已归档作业.json")
        )
        archived_payload = json.loads(package.read(archived_manifest))
        assert archived_payload["items"][0]["archiveId"] == archive.id
        attachment_names = [
            name
            for name in names
            if name.endswith(".pdf")
        ]
        assert len(attachment_names) == 1
        assert attachment_names[0].endswith("未截止.pdf")
        manifest = json.loads(
            package.read(next(name for name in names if name.endswith("manifest.json")))
        )
        assert any(
            entry.get("kind") == "archived_assignments"
            for entry in manifest["files"]
        )


def test_submission_finalization_and_assignment_mutations_are_locked(
    client: TestClient,
    repo: Repository,
    world: dict[str, str],
) -> None:
    locked = _add_archive(
        repo,
        world,
        status="queued",
        archived_at=None,
        expires_at=None,
        cleanup_status="pending",
        storage_id=None,
        assignment_id=world["future_assignment"],
    )
    student_headers = _student_headers(repo)
    upload = client.post(
        f"/assignments/{world['future_assignment']}/submissions",
        headers=student_headers,
        files={"files": ("blocked.pdf", b"blocked", "application/pdf")},
        data={"comment": "should not commit"},
    )
    assert upload.status_code == 409
    assert upload.json()["detail"]["error_code"] == "ASSIGNMENT_ARCHIVE_LOCKED"
    with repo.session.no_autoflush:
        count = (
            repo.session.query(Submission)
            .filter(Submission.assignment_id == world["future_assignment"])
            .count()
        )
        assert count == 1

    teacher_headers = _headers(repo, "archive-teacher")
    update = client.put(
        f"/assignments/{world['future_assignment']}",
        headers=teacher_headers,
        json={
            "title": "尝试延期",
            "content": "",
            "courseId": world["course"],
            "allowedFileTypes": [".pdf"],
            "maxFileSizeMB": 5,
            "deadline": "2027-01-01T10:00:00",
        },
    )
    assert update.status_code == 409
    assert update.json()["detail"]["error_code"] == "ASSIGNMENT_ARCHIVE_LOCKED"
    delete = client.delete(
        f"/assignments/{world['future_assignment']}", headers=teacher_headers
    )
    assert delete.status_code == 409
    assert delete.json()["detail"]["error_code"] == "ARCHIVE_DELETE_REQUIRED"
    course_delete = client.delete(
        f"/courses/{world['course']}", headers=teacher_headers
    )
    assert course_delete.status_code == 409
    class_delete = client.delete(
        f"/classes/{world['class']}", headers=teacher_headers
    )
    assert class_delete.status_code == 409
    assert repo.get_archive(locked.id) is not None


def test_deleted_archive_tombstone_does_not_block_later_assignment_delete(
    client: TestClient,
    repo: Repository,
    world: dict[str, str],
) -> None:
    tombstone = _ready_archive(repo, world)
    with repo.transaction():
        tombstone.status = "deleted"
        tombstone.deleted_by = world["admin"]
        tombstone.deleted_at = CN_NOW
        repo.session.add(
            ArchiveCleanupItem(
                id="c" * 32,
                archive_id=tombstone.id,
                storage_id="archive-original",
                filename="正式作业.pdf",
                expected_size=23,
                sha256="b" * 64,
                status="completed",
                created_at=CN_NOW,
                updated_at=CN_NOW,
                completed_at=CN_NOW,
            )
        )

    teacher_headers = _headers(repo, "archive-teacher")
    removed = client.delete(
        f"/assignments/{world['assignment']}", headers=teacher_headers
    )
    assert removed.status_code == 200, removed.text
    assert removed.json() == {"status": "ok"}

    with repo.session.no_autoflush:
        assert repo.get_assignment(world["assignment"]) is None
        assert repo.get_archive(tombstone.id) is None
        assert repo.session.get(ArchiveCleanupItem, "c" * 32) is None
        assert (
            repo.session.query(Submission)
            .filter(Submission.assignment_id == world["assignment"])
            .count()
            == 0
        )


def test_deleted_archive_tombstones_do_not_block_course_cascade_delete(
    client: TestClient,
    repo: Repository,
    world: dict[str, str],
) -> None:
    for assignment_id in (world["assignment"], world["future_assignment"]):
        tombstone = _ready_archive(repo, world, assignment_id=assignment_id)
        with repo.transaction():
            tombstone.status = "deleted"
            tombstone.deleted_by = world["admin"]
            tombstone.deleted_at = CN_NOW

    teacher_headers = _headers(repo, "archive-teacher")
    removed = client.delete(
        f"/courses/{world['course']}", headers=teacher_headers
    )
    assert removed.status_code == 200, removed.text
    assert repo.get_course(world["course"]) is None
    with repo.session.no_autoflush:
        assert repo.session.query(AssignmentArchive).count() == 0


def test_existing_export_artifact_is_revoked_before_link_issue(
    db: tuple[Repository, Path],
    world: dict[str, str],
    client: TestClient,
    tmp_path: Path,
) -> None:
    repo, _ = db
    teacher_headers = _headers(repo, "archive-teacher")
    service = ExportJobService.from_repository(
        repo,
        FakeStorageService(),
        TransferLimits(export_temp_dir=str(tmp_path / "exports")),
    )
    from app.api.deps import CurrentUser

    teacher = repo.get_user(world["teacher"])
    assert teacher is not None
    owner = CurrentUser(
        role=teacher.role,
        account=teacher.account,
        user_id=teacher.id,
        email_verified=True,
    )
    job = service.store.create_job(
        owner=owner,
        scope_type="assignment",
        scope_id=world["future_assignment"],
        scope_name="未截止作业",
        export_type="archive",
    )
    claimed = service.store.claim_next(worker_id="test", lease_seconds=60)
    assert claimed is not None and claimed["id"] == job["id"]
    artifact = service.store.export_root / job["id"] / "old.zip"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_bytes(b"old export")
    assert service.store.finish_succeeded(
        job["id"],
        str(claimed["claim_token"]),
        artifact_path=str(artifact),
        artifact_filename="old.zip",
        artifact_media_type="application/zip",
        artifact_bytes=artifact.stat().st_size,
        missing_count=0,
        files_done=1,
        files_total=1,
        result={},
    )

    # A later archive publication invalidates the pre-existing package and link.
    _add_archive(
        repo,
        world,
        status="ready",
        archived_at=CN_NOW,
        expires_at=CN_NOW + timedelta(hours=168),
        assignment_id=world["future_assignment"],
    )
    denied = client.post(
        f"/export-jobs/{job['id']}/download-token", headers=teacher_headers
    )
    assert denied.status_code == 410
    assert denied.json()["detail"]["error_code"] == "EXPORT_ARCHIVE_SUPERSEDED"
    assert not artifact.exists()
    assert service.store.get_job(job["id"])["status"] == "expired"


def test_tar_zst_stored_archive_downloads_as_standard_zip(
    client: TestClient,
    repo: Repository,
    storage: FakeStorageService,
    world: dict[str, str],
) -> None:
    from app.services.archive_package import ZSTD_MAGIC, build_verified_archive, capture_snapshot

    storage.objects["archive-original"] = b"student-attachment-body"
    snapshot = capture_snapshot(repo, world["assignment"])
    built = build_verified_archive(storage, snapshot, "http-zst-download", lambda _v: None)
    assert built["storage_id"].endswith(".tar.zst")
    assert built["filename"].endswith(".zip")
    stored_bytes = storage.load(built["storage_id"])
    assert stored_bytes is not None and stored_bytes.startswith(ZSTD_MAGIC)

    archive = _add_archive(
        repo,
        world,
        status="ready",
        archived_at=CN_NOW,
        expires_at=CN_NOW + timedelta(hours=168),
        storage_id=built["storage_id"],
    )
    with repo.transaction():
        archive.filename = built["filename"]
        archive.sha256 = built["sha256"]
        archive.archive_size = int(built["archive_size"])
        archive.original_size = int(built["original_size"])
        archive.file_count = int(built["file_count"])

    teacher_headers = _headers(repo, "archive-teacher")
    token_resp = client.post(
        f"/archives/{archive.id}/download-token", headers=teacher_headers
    )
    assert token_resp.status_code == 200
    download_path = token_resp.json()["url"].removeprefix("/api")

    head_resp = client.head(download_path)
    assert head_resp.status_code == 200
    assert head_resp.headers["content-type"] == "application/zip"
    assert head_resp.headers.get("x-accel-buffering") == "no"
    assert "content-length" not in head_resp.headers
    assert ".zip" in head_resp.headers["content-disposition"]

    get_resp = client.get(download_path)
    assert get_resp.status_code == 200
    assert get_resp.headers["content-type"] == "application/zip"
    assert get_resp.headers.get("x-accel-buffering") == "no"
    assert "content-length" not in get_resp.headers
    assert ".zip" in get_resp.headers["content-disposition"]

    with zipfile.ZipFile(io.BytesIO(get_resp.content)) as zf:
        names = zf.namelist()
        assert "作业说明.txt" in names
        assert "全班提交情况.csv" in names
        assert "未交名单.csv" in names
        assert "manifest.json" in names
        attachments = [name for name in names if name.startswith("附件/")]
        assert len(attachments) == 1
        assert zf.read(attachments[0]) == b"student-attachment-body"
