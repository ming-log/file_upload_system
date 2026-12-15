"""作业归档后台生命周期、安全清理、提醒与删除回归。

全部使用临时 SQLite、FakeStorage 与录制邮件替身；不连接真实数据库、MinIO、
SMTP，也不会读取部署 .env。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import pytest

from app.adapters.storage_service import FakeStorageService
from app.archive_worker import (
    ArchiveWorkerConfig,
    ArchiveWorkerService,
)
from app.db import create_all, create_db_engine, create_session_factory
from app.models import (
    ArchiveCleanupItem,
    ArchiveDownloadToken,
    ArchiveWorkerState,
    Assignment,
    AssignmentArchive,
    Submission,
    User,
)
from app.repository import Repository
from app.services.maintenance_service import MaintenanceQueue


BASE = datetime(2026, 1, 1, 9, 0)


class Clock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value


class RecordingEmail:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str, str]] = []
        self.fail = False

    def send_message(self, recipient: str, subject: str, body: str) -> bool:
        self.messages.append((recipient, subject, body))
        return not self.fail


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.db_path = tmp_path / "archive.db"
        self.url = f"sqlite+pysqlite:///{self.db_path}"
        self.engine = create_db_engine(self.url)
        create_all(self.engine)
        self.storage = FakeStorageService()
        self.email = RecordingEmail()
        self.clock = Clock(BASE)
        self.assignment_ids: list[str] = []
        self.teacher_id = ""
        self.course_id = ""
        self.student_id = ""
        self.admin_id = ""
        self._seed_scene()
        self.service = self.make_service()

    def close(self) -> None:
        self.engine.dispose()

    def _seed_scene(self) -> None:
        session = create_session_factory(self.engine)()
        repo = Repository(session)
        try:
            with repo.transaction():
                teacher = repo.create_user(
                    role="teacher",
                    account="archive-teacher",
                    name="归档教师",
                    email="teacher@example.com",
                    password="hash",
                )
                admin = repo.create_user(
                    role="admin",
                    account="archive-admin",
                    name="归档管理员",
                    email="admin@example.com",
                    password="hash",
                )
                clazz = repo.create_class(
                    school="测试大学",
                    grade="2026",
                    major="软件工程",
                    teacher_id=teacher.id,
                )
                course = repo.create_course(
                    semester="2026春",
                    name="归档课程",
                    class_id=clazz.id,
                    teacher_id=teacher.id,
                )
                student = repo.create_user(
                    role="student",
                    account="archive-student",
                    name="归档学生",
                    email="student@example.com",
                    password="hash",
                    student_id="20260001",
                    class_id=clazz.id,
                )
                assignment = repo.create_assignment(
                    title="第一次作业",
                    course_id=course.id,
                    allowed_extensions=[".pdf"],
                    deadline=BASE + timedelta(hours=1),
                )
            self.teacher_id = teacher.id
            self.admin_id = admin.id
            self.course_id = course.id
            self.student_id = student.id
            self.assignment_ids.append(assignment.id)
        finally:
            session.close()

    def make_service(
        self,
        *,
        cleanup: bool = False,
        reminder: bool = False,
        maintenance_queue: Optional[MaintenanceQueue] = None,
    ) -> ArchiveWorkerService:
        return ArchiveWorkerService(
            self.engine,
            self.storage,
            self.email,
            config=ArchiveWorkerConfig(
                enabled=True,
                cleanup_enabled=cleanup,
                reminder_enabled=reminder,
                poll_seconds=1,
                lease_seconds=3600,
                cleanup_lease_seconds=3600,
                reminder_lease_seconds=300,
                deletion_lease_seconds=3600,
                cleanup_batch_size=20,
                reminder_max_attempts=3,
                retry_base_seconds=60,
            ),
            now_provider=self.clock,
            maintenance_queue=maintenance_queue,
        )

    def add_submission(
        self,
        *,
        assignment_id: Optional[str] = None,
        files: Optional[list[dict[str, Any]]] = None,
        student_id: Optional[str] = None,
    ) -> Submission:
        assignment_id = assignment_id or self.assignment_ids[0]
        student_id = student_id or self.student_id
        session = create_session_factory(self.engine)()
        repo = Repository(session)
        try:
            with repo.transaction():
                return repo.create_submission(
                    student_id=student_id,
                    assignment_id=assignment_id,
                    files=files or [],
                    comment="测试备注",
                    submitted_at=self.clock(),
                )
        finally:
            session.close()

    def add_assignment(self, title: str, *, deadline: datetime) -> str:
        session = create_session_factory(self.engine)()
        repo = Repository(session)
        try:
            with repo.transaction():
                assignment = repo.create_assignment(
                    title=title,
                    course_id=self.course_id,
                    allowed_extensions=[".pdf"],
                    deadline=deadline,
                )
                self.assignment_ids.append(assignment.id)
                return assignment.id
        finally:
            session.close()

    def session(self):
        return create_session_factory(self.engine)()


def _snapshot_capture(repo: Repository, assignment_id: str) -> dict[str, Any]:
    assignment = repo.get_assignment(assignment_id)
    assert assignment is not None
    files: list[dict[str, Any]] = []
    for submission in repo.list_submissions(assignment_id=assignment_id):
        for raw in submission.files:
            item = dict(raw)
            item["submissionId"] = submission.id
            item["studentId"] = submission.student_id
            files.append(item)
    files.sort(key=lambda item: (item["studentId"], item["name"], item["storageId"]))
    return {
        "assignmentId": assignment.id,
        "assignmentTitle": assignment.title,
        "deadline": assignment.deadline.isoformat(timespec="seconds"),
        "files": files,
    }


def _builder(storage: FakeStorageService):
    def build(
        _storage: FakeStorageService,
        snapshot: dict[str, Any],
        attempt_id: str,
        progress,
    ) -> dict[str, Any]:
        progress(10)
        payload = json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode("utf-8")
        storage_id = f"archives/{attempt_id}/作业.zip"
        storage.objects[storage_id] = payload
        progress(100)
        return {
            "storage_id": storage_id,
            "filename": "归档课程_第一次作业_20260101_deadbeef.zip",
            "sha256": hashlib.sha256(payload).hexdigest(),
            "archive_size": len(payload),
            "original_size": sum(int(item.get("size") or 0) for item in snapshot["files"]),
            "file_count": len(snapshot["files"]),
            "manifest": {"files": snapshot["files"]},
        }

    return build


def _verifier(storage: FakeStorageService):
    def verify(_storage: FakeStorageService, storage_id: str, sha256: str) -> bool:
        data = storage.objects.get(storage_id)
        return data is not None and hashlib.sha256(data).hexdigest() == sha256

    return verify


def _add_source(
    harness: Harness,
    storage_id: str,
    *,
    name: str,
    data: bytes,
    assignment_id: Optional[str] = None,
) -> dict[str, Any]:
    harness.storage.objects[storage_id] = data
    metadata = {
        "name": name,
        "size": len(data),
        "storageId": storage_id,
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    harness.add_submission(assignment_id=assignment_id, files=[metadata])
    return metadata


def _configure_package(harness: Harness) -> None:
    harness.service._snapshot_capture = _snapshot_capture
    harness.service._archive_builder = _builder(harness.storage)
    harness.service._archive_verifier = _verifier(harness.storage)


def _run_due_build(harness: Harness, *, later: datetime) -> dict[str, Any]:
    harness.clock.value = later
    _configure_package(harness)
    assert harness.service.scan_due_assignments(now=later) == 1
    result = harness.service.build_next(now=later)
    assert result is not None
    return result


@pytest.fixture()
def harness(tmp_path: Path):
    value = Harness(tmp_path)
    try:
        value.service.ensure_state(now=BASE)
        yield value
    finally:
        value.close()


def test_first_enable_time_is_persistent_and_history_is_not_auto_archived(
    harness: Harness,
) -> None:
    assert harness.service.ensure_state(now=BASE) == BASE
    historical = harness.add_assignment(
        "上线前历史作业", deadline=BASE - timedelta(minutes=5)
    )
    harness.clock.value = BASE + timedelta(days=2)
    _configure_package(harness)

    # A restarted service reuses the persisted first-enable timestamp.
    restarted = harness.make_service()
    restarted._snapshot_capture = _snapshot_capture
    restarted._archive_builder = _builder(harness.storage)
    restarted._archive_verifier = _verifier(harness.storage)
    assert restarted.ensure_state(now=BASE + timedelta(days=3)) == BASE
    assert restarted.scan_due_assignments(now=BASE + timedelta(days=2)) == 1

    session = harness.session()
    try:
        rows = list(session.query(AssignmentArchive).all())
        assert len(rows) == 1
        assert rows[0].assignment_id == harness.assignment_ids[0]
        assert historical not in {row.assignment_id for row in rows}
        assert rows[0].status == "queued"
    finally:
        session.close()

    result = restarted.build_next(now=BASE + timedelta(days=2))
    assert result is not None and result["status"] == "ready"
    published_at = result["archivedAt"]
    session = harness.session()
    try:
        archive = session.query(AssignmentArchive).one()
        assert archive.archived_at == published_at
        assert archive.teacher_expires_at == published_at + timedelta(hours=168)
        assert archive.progress == 100
        assert archive.cleanup_total == 0
        assert session.query(ArchiveWorkerState).one().first_enabled_at == BASE
    finally:
        session.close()

    # The unique assignment row prevents a second publication after restart.
    assert restarted.scan_due_assignments(now=BASE + timedelta(days=3)) == 0
    assert restarted.build_next(now=BASE + timedelta(days=3)) is None


def test_snapshot_change_before_publish_fails_without_deleting_source(
    harness: Harness,
) -> None:
    source = _add_source(
        harness,
        "source/a.pdf",
        name="a.pdf",
        data=b"original-a",
    )
    harness.clock.value = BASE + timedelta(days=2)
    assert harness.service.ensure_state(now=BASE) == BASE
    assert harness.service.scan_due_assignments(now=harness.clock.value) == 1

    def changing_builder(storage, snapshot, attempt_id, progress):
        progress(10)
        # A resubmit lands after the first snapshot but before the publish lock.
        session = harness.session()
        repo = Repository(session)
        try:
            with repo.transaction():
                submission = repo.get_submission_for(
                    harness.student_id, snapshot["assignmentId"]
                )
                assert submission is not None
                submission.files = [
                    source,
                    {
                        "name": "late.pdf",
                        "size": 7,
                        "storageId": "source/late.pdf",
                        "sha256": hashlib.sha256(b"late").hexdigest(),
                    },
                ]
        finally:
            session.close()
        harness.storage.objects["source/late.pdf"] = b"late"
        payload = b"candidate"
        storage.objects[f"archives/{attempt_id}.zip"] = payload
        progress(100)
        return {
            "storage_id": f"archives/{attempt_id}.zip",
            "filename": "candidate.zip",
            "sha256": hashlib.sha256(payload).hexdigest(),
            "archive_size": len(payload),
            "original_size": int(source["size"]) + 4,
            "file_count": 2,
            "manifest": {"files": snapshot["files"]},
        }

    harness.service._snapshot_capture = _snapshot_capture
    harness.service._archive_builder = changing_builder
    harness.service._archive_verifier = _verifier(harness.storage)
    result = harness.service.build_next(now=harness.clock.value)
    assert result is not None and result["status"] == "failed"
    assert "ARCHIVE_SNAPSHOT_CHANGED" in result["error"]
    assert harness.storage.objects["source/a.pdf"] == b"original-a"
    assert harness.storage.objects["source/late.pdf"] == b"late"
    assert not any(key.startswith("archives/") for key in harness.storage.objects)

    session = harness.session()
    try:
        archive = session.query(AssignmentArchive).one()
        assert archive.status == "failed"
        assert archive.archived_at is None
    finally:
        session.close()


def test_archive_verification_failure_never_authorizes_source_cleanup(
    harness: Harness,
) -> None:
    _add_source(harness, "source/keep.pdf", name="keep.pdf", data=b"keep-me")
    harness.service = harness.make_service(cleanup=True)
    harness.service._snapshot_capture = _snapshot_capture
    harness.service._archive_builder = _builder(harness.storage)
    harness.service._archive_verifier = lambda *_args: False
    harness.clock.value = BASE + timedelta(days=2)
    assert harness.service.scan_due_assignments(now=harness.clock.value) == 1

    result = harness.service.build_next(now=harness.clock.value)
    assert result is not None and result["status"] == "failed"
    assert harness.storage.objects["source/keep.pdf"] == b"keep-me"
    assert not any(key.startswith("archives/") for key in harness.storage.objects)

    session = harness.session()
    try:
        archive = session.query(AssignmentArchive).one()
        assert archive.status == "failed"
        assert archive.storage_id is None
        assert archive.archived_at is None
    finally:
        session.close()


def test_cleanup_deletes_exclusive_source_but_keeps_shared_reference(
    harness: Harness,
) -> None:
    other_assignment = harness.add_assignment(
        "其他作业", deadline=BASE + timedelta(days=10)
    )
    harness.add_submission(
        assignment_id=other_assignment,
        files=[
            {
                "name": "shared.pdf",
                "size": 6,
                "storageId": "source/shared.pdf",
                "sha256": hashlib.sha256(b"shared").hexdigest(),
            }
        ],
    )
    harness.storage.objects["source/shared.pdf"] = b"shared"
    harness.storage.objects["source/own.pdf"] = b"own"
    harness.add_submission(
        files=[
            {
                "name": "shared.pdf",
                "size": 6,
                "storageId": "source/shared.pdf",
                "sha256": hashlib.sha256(b"shared").hexdigest(),
            },
            {
                "name": "own.pdf",
                "size": 3,
                "storageId": "source/own.pdf",
                "sha256": hashlib.sha256(b"own").hexdigest(),
            },
        ]
    )
    harness.service = harness.make_service(cleanup=True)
    _configure_package(harness)
    harness.clock.value = BASE + timedelta(days=2)
    assert harness.service.scan_due_assignments(now=harness.clock.value) == 1
    archived = harness.service.build_next(now=harness.clock.value)
    assert archived is not None and archived["status"] == "ready"
    archive_storage_id = next(key for key in harness.storage.objects if key.startswith("archives/"))

    cleanup = harness.service.process_cleanup_next(now=harness.clock.value)
    assert cleanup is not None and cleanup["status"] == "completed"
    assert "source/own.pdf" not in harness.storage.objects
    assert harness.storage.objects["source/shared.pdf"] == b"shared"
    assert harness.storage.objects[archive_storage_id]

    session = harness.session()
    try:
        archive = session.query(AssignmentArchive).one()
        assert archive.cleanup_status == "completed"
        assert archive.cleanup_done == archive.cleanup_total == 2
        skipped = session.query(ArchiveCleanupItem).filter_by(status="skipped").one()
        assert skipped.skip_reason == "shared-reference"
    finally:
        session.close()


def test_active_maintenance_lease_defers_cleanup_then_resumes(
    harness: Harness, tmp_path: Path
) -> None:
    leased_id = "source/0123456789abcdef0123456789abcdef-leased.pdf"
    _add_source(harness, leased_id, name="leased.pdf", data=b"leased")
    queue = MaintenanceQueue(tmp_path / "maintenance.sqlite3")
    queue.register_lease([leased_id], owner="upload", ttl_seconds=600)
    harness.service = harness.make_service(cleanup=True, maintenance_queue=queue)
    _configure_package(harness)
    harness.clock.value = BASE + timedelta(days=2)
    assert harness.service.scan_due_assignments(now=harness.clock.value) == 1
    assert harness.service.build_next(now=harness.clock.value)["status"] == "ready"

    first = harness.service.process_cleanup_next(now=harness.clock.value)
    assert first is not None and first["status"] == "pending"
    assert harness.storage.objects[leased_id] == b"leased"

    queue.release_leases([leased_id], owner="upload")
    later = harness.clock.value + timedelta(minutes=10)
    second = harness.service.process_cleanup_next(now=later)
    assert second is not None and second["status"] == "completed"
    assert leased_id not in harness.storage.objects


def test_admin_delete_waits_for_download_stream_and_keeps_tombstone(
    harness: Harness,
) -> None:
    other_assignment = harness.add_assignment(
        "共享引用作业", deadline=BASE + timedelta(days=10)
    )
    harness.add_submission(
        assignment_id=other_assignment,
        files=[
            {
                "name": "shared.pdf",
                "size": 6,
                "storageId": "source/shared-delete.pdf",
                "sha256": hashlib.sha256(b"shared").hexdigest(),
            }
        ],
    )
    harness.storage.objects["source/shared-delete.pdf"] = b"shared"
    harness.storage.objects["source/delete.pdf"] = b"delete"
    harness.add_submission(
        files=[
            {
                "name": "delete.pdf",
                "size": 6,
                "storageId": "source/delete.pdf",
                "sha256": hashlib.sha256(b"delete").hexdigest(),
            },
            {
                "name": "shared.pdf",
                "size": 6,
                "storageId": "source/shared-delete.pdf",
                "sha256": hashlib.sha256(b"shared").hexdigest(),
            },
        ]
    )
    _configure_package(harness)
    harness.clock.value = BASE + timedelta(days=2)
    assert harness.service.scan_due_assignments(now=harness.clock.value) == 1
    assert harness.service.build_next(now=harness.clock.value)["status"] == "ready"

    session = harness.session()
    try:
        archive = session.query(AssignmentArchive).one()
        archive.status = "deleting"
        archive.deleted_by = harness.admin_id
        archive.deletion_next_attempt_at = harness.clock.value
        session.add(
            ArchiveDownloadToken(
                token_hash="a" * 64,
                archive_id=archive.id,
                owner_id=harness.teacher_id,
                session_id="session-1",
                created_at=harness.clock.value,
                expires_at=harness.clock.value + timedelta(minutes=5),
                used_at=harness.clock.value,
                started_at=harness.clock.value,
                lease_expires_at=harness.clock.value + timedelta(minutes=5),
                completed_at=None,
            )
        )
        session.commit()
        archive_id = archive.id
        archive_storage = archive.storage_id
    finally:
        session.close()

    waiting = harness.service.process_deletion_next(now=harness.clock.value)
    assert waiting is not None and waiting["status"] == "waiting-download"
    assert "source/delete.pdf" in harness.storage.objects
    assert archive_storage in harness.storage.objects

    session = harness.session()
    try:
        token = session.get(ArchiveDownloadToken, "a" * 64)
        assert token is not None
        token.completed_at = harness.clock.value
        session.commit()
    finally:
        session.close()

    deleted_at = harness.clock.value + timedelta(seconds=31)
    harness.clock.value = deleted_at
    deleted = harness.service.process_deletion_next(now=deleted_at)
    assert deleted is not None and deleted["status"] == "deleted"
    assert "source/delete.pdf" not in harness.storage.objects
    assert harness.storage.objects["source/shared-delete.pdf"] == b"shared"
    assert archive_storage not in harness.storage.objects

    session = harness.session()
    try:
        tombstone = session.get(AssignmentArchive, archive_id)
        assert tombstone is not None
        assert tombstone.status == "deleted"
        assert tombstone.deleted_at == deleted_at
        assert tombstone.deleted_by == harness.admin_id
        assert tombstone.snapshot_json
        assert tombstone.delete_summary_json
        assert tombstone.archived_at is not None
    finally:
        session.close()

    # A tombstone owns the unique assignment key and prevents re-publication.
    assert harness.service.scan_due_assignments(
        now=harness.clock.value + timedelta(days=2)
    ) == 0
    assert harness.service.build_next(
        now=harness.clock.value + timedelta(days=2)
    ) is None


def test_failed_archive_admin_delete_does_not_delete_originals(
    harness: Harness,
) -> None:
    _add_source(
        harness,
        "source/failed-keep.pdf",
        name="failed-keep.pdf",
        data=b"never-delete",
    )
    harness.clock.value = BASE + timedelta(days=2)
    harness.service._snapshot_capture = _snapshot_capture
    harness.service._archive_builder = _builder(harness.storage)
    harness.service._archive_verifier = lambda *_args: False
    assert harness.service.scan_due_assignments(now=harness.clock.value) == 1
    assert harness.service.build_next(now=harness.clock.value)["status"] == "failed"

    session = harness.session()
    try:
        archive = session.query(AssignmentArchive).one()
        archive.status = "deleting"
        archive.deleted_by = harness.admin_id
        session.commit()
        archive_id = archive.id
    finally:
        session.close()

    result = harness.service.process_deletion_next(now=harness.clock.value)
    assert result is not None and result["status"] == "deleted"
    assert harness.storage.objects["source/failed-keep.pdf"] == b"never-delete"
    session = harness.session()
    try:
        tombstone = session.get(AssignmentArchive, archive_id)
        assert tombstone is not None and tombstone.status == "deleted"
        assert tombstone.archived_at is None
    finally:
        session.close()


def _ready_archive_for_reminder(
    harness: Harness, archived_at: datetime
) -> str:
    session = harness.session()
    try:
        archive = AssignmentArchive(
            id="r" * 32,
            assignment_id=harness.assignment_ids[0],
            course_id=harness.course_id,
            teacher_id=harness.teacher_id,
            status="ready",
            progress=100,
            assignment_title="提醒作业",
            course_name="提醒课程",
            teacher_name="归档教师",
            storage_id="archives/reminder.zip",
            filename="reminder.zip",
            sha256="b" * 64,
            archive_size=2048,
            original_size=4096,
            file_count=1,
            archived_at=archived_at,
            teacher_expires_at=archived_at + timedelta(hours=168),
            cleanup_status="completed",
            created_at=archived_at,
            updated_at=archived_at,
        )
        session.add(archive)
        session.commit()
        return archive.id
    finally:
        session.close()


def test_reminder_boundary_sends_once_with_exact_subject_and_body(
    harness: Harness,
) -> None:
    archived_at = BASE
    archive_id = _ready_archive_for_reminder(harness, archived_at)
    harness.service = harness.make_service(reminder=True)
    harness.clock.value = archived_at + timedelta(hours=143, minutes=59)
    assert harness.service.process_reminder_next(now=harness.clock.value) is None
    assert harness.email.messages == []

    harness.clock.value = archived_at + timedelta(hours=144)
    result = harness.service.process_reminder_next(now=harness.clock.value)
    assert result is not None and result["status"] == "sent"
    assert len(harness.email.messages) == 1
    recipient, subject, body = harness.email.messages[0]
    assert recipient == "teacher@example.com"
    assert subject == "【作业提交系统】《提醒课程》作业归档下载权限即将到期"
    expires_text = (archived_at + timedelta(hours=168)).strftime(
        "%Y 年 %m 月 %d 日 %H:%M"
    )
    assert expires_text in body
    assert "2.0 KB" in body
    assert "https://ufs.minglog.cn" in body

    assert harness.service.process_reminder_next(
        now=harness.clock.value + timedelta(minutes=5)
    ) is None
    assert len(harness.email.messages) == 1
    session = harness.session()
    try:
        archive = session.get(AssignmentArchive, archive_id)
        assert archive.reminder_sent_at == archived_at + timedelta(hours=144)
        assert archive.reminder_attempts == 0
    finally:
        session.close()


def test_reminder_failures_back_off_and_notify_admin_after_max_attempts(
    harness: Harness,
) -> None:
    archived_at = BASE
    archive_id = _ready_archive_for_reminder(harness, archived_at)
    harness.service = harness.make_service(reminder=True)
    harness.email.fail = True

    first_at = archived_at + timedelta(hours=144)
    harness.clock.value = first_at
    assert harness.service.process_reminder_next(now=first_at)["status"] == "retrying"
    session = harness.session()
    try:
        archive = session.get(AssignmentArchive, archive_id)
        assert archive.reminder_attempts == 1
        assert archive.reminder_next_attempt_at == first_at + timedelta(seconds=60)
    finally:
        session.close()

    second_at = first_at + timedelta(seconds=60)
    harness.clock.value = second_at
    assert harness.service.process_reminder_next(now=second_at)["status"] == "retrying"
    third_at = second_at + timedelta(seconds=120)
    harness.clock.value = third_at
    assert harness.service.process_reminder_next(now=third_at)["status"] == "retrying"

    session = harness.session()
    try:
        archive = session.get(AssignmentArchive, archive_id)
        assert archive.reminder_attempts == 3
        assert archive.reminder_sent_at is None
        assert archive.admin_notified_at == third_at
    finally:
        session.close()
    assert len(harness.email.messages) == 4
    assert harness.email.messages[-1][0] == "admin@example.com"
    assert "提醒投递失败" in harness.email.messages[-1][1]


def test_build_claim_is_mutually_exclusive_and_expired_running_is_reclaimed(
    harness: Harness,
) -> None:
    harness.clock.value = BASE + timedelta(days=2)
    assert harness.service.scan_due_assignments(now=harness.clock.value) == 1
    first = harness.service.claim_next_build(now=harness.clock.value)
    assert first is not None

    second_service = harness.make_service()
    assert second_service.claim_next_build(now=harness.clock.value) is None

    reclaimed_at = harness.clock.value + timedelta(seconds=3601)
    harness.clock.value = reclaimed_at
    reclaimed = second_service.claim_next_build(now=reclaimed_at)
    assert reclaimed is not None
    assert reclaimed["id"] == first["id"]
    assert reclaimed["claim_token"] != first["claim_token"]

    session = harness.session()
    try:
        archive = session.get(AssignmentArchive, first["id"])
        assert archive.attempt_count == 2
        assert archive.status == "running"
        assert archive.worker_id == second_service.worker_id
    finally:
        session.close()


def test_cleanup_verification_failure_keeps_source_and_b_retry_resumes(
    harness: Harness,
) -> None:
    _add_source(
        harness,
        "source/verify-before-clean.pdf",
        name="verify-before-clean.pdf",
        data=b"safe",
    )
    harness.service = harness.make_service(cleanup=True)
    harness.service._snapshot_capture = _snapshot_capture
    harness.service._archive_builder = _builder(harness.storage)
    harness.service._archive_verifier = _verifier(harness.storage)
    harness.clock.value = BASE + timedelta(days=2)
    assert harness.service.scan_due_assignments(now=harness.clock.value) == 1
    assert harness.service.build_next(now=harness.clock.value)["status"] == "ready"

    harness.service._archive_verifier = lambda *_args: False
    failed = harness.service.process_cleanup_next(now=harness.clock.value)
    assert failed is not None and failed["status"] == "failed"
    assert harness.storage.objects["source/verify-before-clean.pdf"] == b"safe"

    # The B-side retry contract is only a status transition; A must re-queue
    # failed detail rows and then repeat the same safety checks.
    harness.service._archive_verifier = _verifier(harness.storage)
    session = harness.session()
    try:
        archive = session.query(AssignmentArchive).one()
        archive.cleanup_status = "pending"
        archive.cleanup_next_attempt_at = harness.clock.value
        session.commit()
    finally:
        session.close()

    retried = harness.service.process_cleanup_next(now=harness.clock.value)
    assert retried is not None and retried["status"] == "completed"
    assert "source/verify-before-clean.pdf" not in harness.storage.objects


def test_real_package_manifest_digest_authorizes_cleanup_without_declared_sha(
    harness: Harness, tmp_path: Path
) -> None:
    from app.adapters.storage_service import LocalDiskStorageService

    storage = LocalDiskStorageService(str(tmp_path / "actual-storage"))
    saved = storage.save("无声明摘要.pdf", b"actual-package", prefix="submissions")
    assert saved.ok and saved.storage_id
    harness.add_submission(
        files=[
            {
                "name": "无声明摘要.pdf",
                "size": len(b"actual-package"),
                "type": ".pdf",
                "storageId": saved.storage_id,
            }
        ]
    )
    harness.storage = storage
    harness.service = harness.make_service(cleanup=True)
    harness.service.storage = storage
    harness.clock.value = BASE + timedelta(days=2)
    assert harness.service.scan_due_assignments(now=harness.clock.value) == 1
    built = harness.service.build_next(now=harness.clock.value)
    assert built is not None and built["status"] == "ready", built

    session = harness.session()
    try:
        item = session.query(ArchiveCleanupItem).one()
        assert item.sha256 == hashlib.sha256(b"actual-package").hexdigest()
        assert item.expected_size == len(b"actual-package")
    finally:
        session.close()

    cleaned = harness.service.process_cleanup_next(now=harness.clock.value)
    assert cleaned is not None and cleaned["status"] == "completed"
    assert storage.load(saved.storage_id) is None


def test_cleanup_verifies_archive_once_per_batch_not_per_source_file(
    harness: Harness,
) -> None:
    files = []
    for idx in range(5):
        key = f"source/batch-{idx}.txt"
        payload = f"batch-payload-{idx}".encode("utf-8")
        harness.storage.objects[key] = payload
        files.append(
            {
                "name": f"batch-{idx}.txt",
                "size": len(payload),
                "type": ".txt",
                "storageId": key,
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
        )
    harness.add_submission(files=files)
    harness.service = harness.make_service(cleanup=True)
    harness.service._snapshot_capture = _snapshot_capture
    harness.service._archive_builder = _builder(harness.storage)
    verify_calls = 0
    base_verifier = _verifier(harness.storage)

    def counting_verifier(storage, storage_id: str, sha256: str) -> bool:
        nonlocal verify_calls
        verify_calls += 1
        return base_verifier(storage, storage_id, sha256)

    harness.service._archive_verifier = counting_verifier
    harness.clock.value = BASE + timedelta(days=2)
    assert harness.service.scan_due_assignments(now=harness.clock.value) == 1
    assert harness.service.build_next(now=harness.clock.value)["status"] == "ready"
    verify_calls = 0

    cleaned = harness.service.process_cleanup_next(now=harness.clock.value)
    assert cleaned is not None and cleaned["status"] == "completed"
    assert cleaned["processed"] == 5
    # 整批清理只应回读校验正式归档包一次，而不是每删一个原件都重复整包校验。
    assert verify_calls == 1
    for idx in range(5):
        assert f"source/batch-{idx}.txt" not in harness.storage.objects
