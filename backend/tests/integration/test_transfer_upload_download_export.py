"""E 组基础版：上传流、失败补偿、重交清理、下载与导出。

所有测试仅使用内存 SQLite、FakeStorage/local tmp 临时目录和 no-op 邮件，
不会连接真实数据库、MinIO、SMTP，也不会读写项目运行数据。
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import threading
import time
import zipfile
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from app.adapters.email_service import EmailService
from app.adapters.storage_service import (
    FakeStorageService,
    LocalDiskStorageService,
    MinioStorageService,
    StorageResult,
)
from app.api.deps import (
    get_email_service,
    get_repository,
    get_storage_service,
    now_provider,
    to_naive_cn,
)
from app.core.errors import ErrorCode
from app.db import Base, create_session_factory
from app.main import create_app
from app.repository import Repository
from app.services.auth_service import AuthService
from app.services.password_service import hash_password
from app.api.routes.submissions import _iter_artifact
from app.services.transfer_service import (
    TransferLimits,
    effective_total_bytes,
    get_transfer_limits,
    stage_uploads,
)

NOW = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
PASSWORD = "pw123456"


async def _noop_sleep(_seconds: float) -> None:
    return None


async def _noop_sender(_recipient: str | None, _body: str) -> None:
    return None


def _mail_service() -> EmailService:
    return EmailService(
        sender=_noop_sender,
        sleep=_noop_sleep,
        timeout_seconds=0.1,
        max_retries=0,
    )


class ScriptedStorage(FakeStorageService):
    """可控失败/清理结果的内存存储，保留 FakeStorageService 全部接口。"""

    def __init__(self) -> None:
        super().__init__()
        self.fail_on_calls: set[int] = set()
        self.fail_delete_ids: set[str] = set()
        self.delete_call_count = 0
        self.delete_ids: list[str] = []

    def save_file(
        self,
        object_name: str,
        path: str,
        size: int,
        timeout_seconds: float = 30,
        prefix: str | None = None,
    ) -> StorageResult:
        next_call = self.save_call_count + 1
        if next_call in self.fail_on_calls:
            self.save_call_count += 1
            return StorageResult.failed()
        return super().save_file(
            object_name,
            path,
            size,
            timeout_seconds=timeout_seconds,
            prefix=prefix,
        )

    def delete(self, storage_id: str) -> bool:
        self.delete_call_count += 1
        self.delete_ids.append(storage_id)
        if storage_id in self.fail_delete_ids:
            return False
        return super().delete(storage_id)


@pytest.fixture()
def repo() -> Iterator[Repository]:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    import app.models  # noqa: F401

    Base.metadata.create_all(engine)
    session = create_session_factory(engine)()
    try:
        yield Repository(session)
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def storage() -> ScriptedStorage:
    return ScriptedStorage()


@pytest.fixture()
def world(repo: Repository) -> dict[str, str]:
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
            account="teacher",
            name="教师",
            email="teacher@example.com",
            password=hash_password(PASSWORD),
        )
        other_teacher = repo.create_user(
            role="teacher",
            account="other-teacher",
            name="其他教师",
            email="other@example.com",
            password=hash_password(PASSWORD),
        )
        clazz = repo.create_class(
            school="测试大学", grade="2026", major="软件工程", teacher_id=teacher.id
        )
        other_class = repo.create_class(
            school="测试大学", grade="2026", major="计算机", teacher_id=other_teacher.id
        )
        course = repo.create_course(
            semester="2026 秋", name="安全导出", class_id=clazz.id, teacher_id=teacher.id
        )
        other_course = repo.create_course(
            semester="2026 秋", name="其他课程", class_id=other_class.id, teacher_id=other_teacher.id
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
            content="",
            course_id=other_course.id,
            allowed_extensions=[".pdf"],
            max_file_size_mb=5,
            deadline=datetime(2029, 1, 1, 10, 0),
        )
        student = repo.create_user(
            role="student",
            account="S001",
            name="+1,学生\n甲",
            email="s1@example.com",
            password=hash_password(PASSWORD),
            student_id="S001",
            class_id=clazz.id,
        )
        student.email_verified = True
        peer = repo.create_user(
            role="student",
            account="S002",
            name="同学乙",
            email="s2@example.com",
            password=hash_password(PASSWORD),
            student_id="S002",
            class_id=clazz.id,
        )
        peer.email_verified = True
        return {
            "admin": admin.id,
            "teacher": teacher.id,
            "other_teacher": other_teacher.id,
            "class": clazz.id,
            "other_class": other_class.id,
            "course": course.id,
            "other_course": other_course.id,
            "assignment": assignment.id,
            "other_assignment": other_assignment.id,
            "student": student.id,
            "peer": peer.id,
        }


@pytest.fixture()
def client(
    repo: Repository,
    storage: ScriptedStorage,
    world: dict[str, str],
) -> Iterator[TestClient]:
    app = create_app()
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_storage_service] = lambda: storage
    app.dependency_overrides[get_email_service] = _mail_service
    app.dependency_overrides[now_provider] = lambda: NOW
    with TestClient(app) as test_client:
        yield test_client


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _teacher_token(repo: Repository, account: str = "teacher") -> str:
    result = AuthService(repo).login(account, PASSWORD, NOW)
    assert result.ok and result.token
    return result.token


def _student_token(repo: Repository, student_id: str = "S001") -> str:
    result = AuthService(repo).login_student("测试大学", student_id, PASSWORD, NOW)
    assert result.ok and result.token
    return result.token


def _submit(
    client: TestClient,
    repo: Repository,
    assignment_id: str,
    files: list[tuple[str, bytes, str]],
    *,
    field: str = "files",
    comment: str = "",
):
    return client.post(
        f"/assignments/{assignment_id}/submissions",
        headers=_auth(_student_token(repo)),
        files=[(field, item) for item in files],
        data={"comment": comment},
    )


def _set_deadline(repo: Repository, assignment_id: str, deadline: datetime) -> None:
    assignment = repo.get_assignment(assignment_id)
    assert assignment is not None
    with repo.transaction():
        assignment.deadline = deadline


def test_upload_streams_multiple_files_and_records_sha256(
    client: TestClient,
    repo: Repository,
    storage: ScriptedStorage,
    world: dict[str, str],
) -> None:
    payload_a = b"a" * (1024 * 1024 + 17)
    payload_b = b"\x00pdf-data\xff"
    response = _submit(
        client,
        repo,
        world["assignment"],
        [
            ("first.pdf", payload_a, "application/pdf"),
            ("second.pdf", payload_b, "application/pdf"),
        ],
        comment="完整提交",
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["totalSize"] == len(payload_a) + len(payload_b)
    assert body["file_name"] == "first.pdf, second.pdf"
    assert body["operationId"]
    assert [item["sha256"] for item in body["files"]] == [
        hashlib.sha256(payload_a).hexdigest(),
        hashlib.sha256(payload_b).hexdigest(),
    ]
    assert sorted(storage.objects.values()) == sorted([payload_a, payload_b])
    assert len(repo.list_submissions(student_id=world["student"])) == 1

    # 历史单数 file 字段仍然可用。
    legacy = _submit(
        client,
        repo,
        world["assignment"],
        [("legacy.pdf", b"legacy", "application/pdf")],
        field="file",
    )
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["files"][0]["name"] == "legacy.pdf"


def test_upload_count_and_total_limits_are_configurable(
    client: TestClient,
    repo: Repository,
    storage: ScriptedStorage,
    world: dict[str, str],
) -> None:
    limits = TransferLimits(max_files=2, total_bytes=2 * 1024 * 1024)
    client.app.dependency_overrides[get_transfer_limits] = lambda: limits

    too_many = _submit(
        client,
        repo,
        world["assignment"],
        [
            ("a.pdf", b"a", "application/pdf"),
            ("b.pdf", b"b", "application/pdf"),
            ("c.pdf", b"c", "application/pdf"),
        ],
    )
    assert too_many.status_code == 400
    assert too_many.json()["detail"]["error_code"] == "BATCH_LIMIT_EXCEEDED"
    assert storage.save_call_count == 0

    client.app.dependency_overrides[get_transfer_limits] = lambda: TransferLimits(
        max_files=10, total_bytes=2 * 1024 * 1024
    )
    too_large = _submit(
        client,
        repo,
        world["assignment"],
        [
            ("a.pdf", b"a" * (1024 * 1024), "application/pdf"),
            ("b.pdf", b"b" * (1024 * 1024), "application/pdf"),
            ("c.pdf", b"c" * (1024 * 1024), "application/pdf"),
            ("d.pdf", b"d" * (1024 * 1024), "application/pdf"),
            ("e.pdf", b"e" * (1024 * 1024), "application/pdf"),
            ("f.pdf", b"f" * (1024 * 1024), "application/pdf"),
        ],
    )
    assert too_large.status_code == 413
    assert too_large.json()["detail"]["error_code"] == "FILE_TOO_LARGE"
    assert storage.save_call_count == 0

    # 历史作业单件上限大于新业务整单值时，整单值至少放宽到该单件上限。
    assert effective_total_bytes(limits, 5) == 5 * 1024 * 1024


def test_failed_second_file_compensates_first_object(
    client: TestClient,
    repo: Repository,
    storage: ScriptedStorage,
    world: dict[str, str],
) -> None:
    storage.fail_on_calls = {2}
    response = _submit(
        client,
        repo,
        world["assignment"],
        [
            ("a.pdf", b"a", "application/pdf"),
            ("b.pdf", b"b", "application/pdf"),
        ],
    )
    assert response.status_code == 502, response.text
    assert response.json()["detail"]["error_code"] == "STORAGE_FAILED"
    assert storage.save_call_count == 2
    assert storage.delete_call_count == 1
    assert storage.objects == {}
    assert repo.list_submissions(student_id=world["student"]) == []


def test_submission_at_exact_deadline_is_accepted_and_uses_dependency_now(
    client: TestClient,
    repo: Repository,
    storage: ScriptedStorage,
    world: dict[str, str],
) -> None:
    deadline = to_naive_cn(NOW)
    _set_deadline(repo, world["assignment"], deadline)
    response = _submit(
        client,
        repo,
        world["assignment"],
        [("equal.pdf", b"equal", "application/pdf")],
    )
    assert response.status_code == 200, response.text
    stored = repo.get_submission_for(world["student"], world["assignment"])
    assert stored is not None
    assert stored.submitted_at == deadline
    assert response.json()["submittedAt"] == "2026-12-14 12:00:00"
    assert storage.save_call_count == 1


def test_submission_one_microsecond_late_is_rejected_before_storage(
    client: TestClient,
    repo: Repository,
    storage: ScriptedStorage,
    world: dict[str, str],
) -> None:
    _set_deadline(repo, world["assignment"], to_naive_cn(NOW))
    client.app.dependency_overrides[now_provider] = lambda: NOW + timedelta(microseconds=1)
    response = _submit(
        client,
        repo,
        world["assignment"],
        [("late.pdf", b"late", "application/pdf")],
    )
    assert response.status_code == 422
    assert response.json()["detail"]["error_code"] == "DEADLINE_PASSED"
    assert storage.save_call_count == 0
    assert repo.get_submission_for(world["student"], world["assignment"]) is None


def test_slow_storage_does_not_consume_deadline_after_server_receipt(
    client: TestClient,
    repo: Repository,
    storage: ScriptedStorage,
    world: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received_at = NOW - timedelta(microseconds=1)
    expected_submitted_at = to_naive_cn(received_at)
    _set_deadline(repo, world["assignment"], to_naive_cn(NOW))
    client.app.dependency_overrides[now_provider] = lambda: received_at
    original_save_file = storage.save_file

    def slow_save_file(*args, **kwargs):
        time.sleep(0.2)
        return original_save_file(*args, **kwargs)

    monkeypatch.setattr(storage, "save_file", slow_save_file)
    started = time.monotonic()
    response = _submit(
        client,
        repo,
        world["assignment"],
        [("on-time.pdf", b"on-time", "application/pdf")],
    )
    elapsed = time.monotonic() - started

    assert response.status_code == 200, response.text
    assert elapsed >= 0.15
    stored = repo.get_submission_for(world["student"], world["assignment"])
    assert stored is not None
    assert stored.submitted_at == expected_submitted_at


def test_storage_timeout_maps_to_504_and_keeps_no_submission(
    client: TestClient,
    repo: Repository,
    storage: ScriptedStorage,
    world: dict[str, str],
) -> None:
    storage.set_mode(timeout=True)
    response = _submit(
        client,
        repo,
        world["assignment"],
        [("timeout.pdf", b"payload", "application/pdf")],
    )
    assert response.status_code == 504, response.text
    assert response.json()["detail"]["error_code"] == "STORAGE_TIMEOUT"
    assert storage.save_call_count == 1
    assert repo.list_submissions(student_id=world["student"]) == []


def test_database_failure_compensates_new_objects_and_keeps_old_submission(
    client: TestClient,
    repo: Repository,
    storage: ScriptedStorage,
    world: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage.objects["old.pdf"] = b"old"
    with repo.transaction():
        repo.create_submission(
            student_id=world["student"],
            assignment_id=world["assignment"],
            files=[
                {
                    "name": "old.pdf",
                    "size": 3,
                    "type": ".pdf",
                    "storageId": "old.pdf",
                }
            ],
            comment="old",
            submitted_at=datetime(2026, 12, 1, 10, 0),
        )

    def fail_upsert(**_kwargs):
        raise RuntimeError("simulated database failure")

    monkeypatch.setattr(repo, "upsert_submission", fail_upsert)
    with pytest.raises(RuntimeError, match="simulated database failure"):
        _submit(
            client,
            repo,
            world["assignment"],
            [("new.pdf", b"new", "application/pdf")],
        )

    assert storage.objects == {"old.pdf": b"old"}
    assert storage.delete_call_count == 1
    old = repo.get_submission_for(world["student"], world["assignment"])
    assert old is not None and old.comment == "old"


def test_replacement_only_removes_unreferenced_old_objects(
    client: TestClient,
    repo: Repository,
    storage: ScriptedStorage,
    world: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.transfer_service as transfer_module

    monkeypatch.setattr(transfer_module, "_REFERENCE_QUERY_BATCH_SIZE", 1)

    def fail_full_table_read(*_args, **_kwargs):
        raise AssertionError("cleanup must query only candidate submission rows")

    monkeypatch.setattr(repo, "list_submissions", fail_full_table_read)
    storage.objects["old-unique.pdf"] = b"old-unique"
    storage.objects["shared.pdf"] = b"shared"
    with repo.transaction():
        repo.create_submission(
            student_id=world["student"],
            assignment_id=world["assignment"],
            files=[
                {
                    "name": "old-unique.pdf",
                    "size": 10,
                    "type": ".pdf",
                    "storageId": "old-unique.pdf",
                },
                {
                    "name": "shared.pdf",
                    "size": 6,
                    "type": ".pdf",
                    "storageId": "shared.pdf",
                },
            ],
            comment="old",
            submitted_at=datetime(2026, 12, 1, 10, 0),
        )
        repo.create_submission(
            student_id=world["peer"],
            assignment_id=world["assignment"],
            files=[
                {
                    "name": "shared.pdf",
                    "size": 6,
                    "type": ".pdf",
                    "storageId": "shared.pdf",
                }
            ],
            comment="peer",
            submitted_at=datetime(2026, 12, 2, 10, 0),
        )

    response = _submit(
        client,
        repo,
        world["assignment"],
        [("new.pdf", b"new", "application/pdf")],
        comment="replacement",
    )
    assert response.status_code == 200, response.text
    assert "old-unique.pdf" not in storage.objects
    assert storage.objects["shared.pdf"] == b"shared"
    assert response.json()["cleanup"]["deleted"] == 1
    assert response.json()["cleanup"]["keptReferenced"] == 1
    current = repo.get_submission_for(world["student"], world["assignment"])
    assert current is not None and current.comment == "replacement"
    assert current.files[0]["sha256"] == hashlib.sha256(b"new").hexdigest()


def test_cleanup_failure_is_reported_without_failing_submission(
    client: TestClient,
    repo: Repository,
    storage: ScriptedStorage,
    world: dict[str, str],
) -> None:
    storage.objects["must-stay.pdf"] = b"old"
    storage.fail_delete_ids.add("must-stay.pdf")
    with repo.transaction():
        repo.create_submission(
            student_id=world["student"],
            assignment_id=world["assignment"],
            files=[
                {
                    "name": "must-stay.pdf",
                    "size": 3,
                    "type": ".pdf",
                    "storageId": "must-stay.pdf",
                }
            ],
            comment="old",
            submitted_at=datetime(2026, 12, 1, 10, 0),
        )

    response = _submit(
        client,
        repo,
        world["assignment"],
        [("new.pdf", b"new", "application/pdf")],
    )
    assert response.status_code == 200, response.text
    cleanup = response.json()["cleanup"]
    assert cleanup["status"] == "failed"
    assert cleanup["failedCount"] == 1
    assert storage.objects["must-stay.pdf"] == b"old"


def test_single_file_download_is_streamed_and_scope_checked(
    client: TestClient,
    repo: Repository,
    storage: ScriptedStorage,
    world: dict[str, str],
) -> None:
    content = b"stream-me" * 200_000
    storage.objects["download.pdf"] = content
    with repo.transaction():
        submission = repo.create_submission(
            student_id=world["student"],
            assignment_id=world["assignment"],
            files=[
                {
                    "name": "下载.pdf",
                    "size": len(content),
                    "type": ".pdf",
                    "storageId": "download.pdf",
                }
            ],
            comment="",
            submitted_at=datetime(2026, 12, 1, 10, 0),
        )

    own = client.get(
        f"/submissions/{submission.id}/file?storageId=download.pdf",
        headers=_auth(_student_token(repo)),
    )
    assert own.status_code == 200
    assert own.content == content
    assert own.headers["content-length"] == str(len(content))
    assert "attachment" in own.headers["content-disposition"]

    other = client.get(
        f"/submissions/{submission.id}/file?storageId=download.pdf",
        headers=_auth(_teacher_token(repo, "other-teacher")),
    )
    assert other.status_code == 403

    cross_upload = client.post(
        f"/assignments/{world['other_assignment']}/submissions",
        headers=_auth(_student_token(repo)),
        files={"files": ("x.pdf", b"x", "application/pdf")},
    )
    assert cross_upload.status_code == 403


def test_export_zip_has_safe_csv_manifest_missing_list_and_cleanup(
    client: TestClient,
    repo: Repository,
    storage: ScriptedStorage,
    world: dict[str, str],
    tmp_path: Path,
) -> None:
    export_dir = tmp_path / "exports"
    client.app.dependency_overrides[get_transfer_limits] = lambda: TransferLimits(
        export_temp_dir=str(export_dir)
    )
    storage.objects["safe-1"] = b"first"
    storage.objects["safe-2"] = b"second"
    with repo.transaction():
        repo.create_submission(
            student_id=world["student"],
            assignment_id=world["assignment"],
            files=[
                {
                    "name": "=HYPERLINK(\"https://x\")。.pdf",
                    "size": 5,
                    "type": ".pdf",
                    "storageId": "safe-1",
                },
                {
                    "name": "=HYPERLINK(\"https://x\")。.pdf",
                    "size": 6,
                    "type": ".pdf",
                    "storageId": "safe-2",
                },
                {
                    "name": "missing.pdf",
                    "size": 1,
                    "type": ".pdf",
                    "storageId": "missing-object",
                },
            ],
            comment="=cmd|' /C calc'!A0\n带,逗号",
            submitted_at=datetime(2026, 12, 1, 10, 0),
        )

    response = client.get(
        f"/assignments/{world['assignment']}/submissions/export",
        headers=_auth(_teacher_token(repo)),
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/zip")
    assert list(export_dir.iterdir()) == []

    archive = zipfile.ZipFile(io.BytesIO(response.content))
    assert archive.testzip() is None
    names = archive.namelist()
    csv_name = next(name for name in names if name.endswith("提交状态表.csv"))
    manifest_name = next(name for name in names if name.endswith("manifest.json"))
    missing_name = next(name for name in names if name.endswith("缺失清单.json"))

    rows = list(csv.reader(io.StringIO(archive.read(csv_name).decode("utf-8-sig"))))
    assert len(rows[0]) == 7
    assert all(len(row) == 7 for row in rows)
    student_row = next(row for row in rows if row[0] == "S001")
    assert student_row[1].startswith("'+1")
    assert student_row[-1].startswith("'=")
    assert row_has_no_formula_prefix(rows)

    manifest = json.loads(archive.read(manifest_name))
    attachment_entries = [
        entry for entry in manifest["files"] if entry.get("kind") is None
    ]
    assert len(attachment_entries) == 2
    assert len({entry["path"] for entry in attachment_entries}) == 2
    for entry in attachment_entries:
        assert hashlib.sha256(archive.read(entry["path"])).hexdigest() == entry["sha256"]
        assert entry["bytes"] == len(archive.read(entry["path"]))

    missing = json.loads(archive.read(missing_name))
    assert missing["count"] == 1
    assert missing["items"][0]["storageId"] == "missing-object"


def row_has_no_formula_prefix(rows: list[list[str]]) -> bool:
    for row in rows:
        for value in row:
            if value and value.lstrip(" ").startswith(("=", "+", "-", "@")):
                return False
    return True


def test_course_export_uses_same_temp_zip_service_and_eight_columns(
    client: TestClient,
    repo: Repository,
    world: dict[str, str],
    tmp_path: Path,
) -> None:
    export_dir = tmp_path / "course-exports"
    client.app.dependency_overrides[get_transfer_limits] = lambda: TransferLimits(
        export_temp_dir=str(export_dir)
    )
    response = client.get(
        f"/courses/{world['course']}/submissions/export",
        headers=_auth(_teacher_token(repo)),
    )
    assert response.status_code == 200, response.text
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    csv_name = next(name for name in archive.namelist() if name.endswith("提交状态表.csv"))
    rows = list(csv.reader(io.StringIO(archive.read(csv_name).decode("utf-8-sig"))))
    assert len(rows[0]) == 8
    assert all(len(row) == 8 for row in rows)
    assert list(export_dir.iterdir()) == []


def test_minio_timeout_returns_quickly_and_does_not_promote_late_upload(tmp_path: Path) -> None:
    source = tmp_path / "payload.pdf"
    source.write_bytes(b"payload")
    release = threading.Event()

    def blocking_put_object(*_args: object, **_kwargs: object) -> None:
        release.wait(timeout=5)

    mock_client = MagicMock()
    mock_client.bucket_exists.return_value = True
    mock_client.put_object.side_effect = blocking_put_object
    service = MinioStorageService(
        endpoint="localhost:9000",
        access_key="test",
        secret_key="test",
        bucket="homework",
        secure=False,
    )
    try:
        with patch.object(service, "_get_client", return_value=mock_client):
            started = time.monotonic()
            result = service.save_file(
                "payload.pdf",
                str(source),
                source.stat().st_size,
                timeout_seconds=0.1,
            )
            elapsed = time.monotonic() - started
    finally:
        release.set()

    assert result.ok is False
    assert result.error_code == ErrorCode.STORAGE_TIMEOUT
    assert elapsed < 1.0
    mock_client.copy_object.assert_not_called()
    time.sleep(0.1)
    assert mock_client.remove_object.called


def test_local_disk_atomic_write_leaves_no_partial_or_temp_file(tmp_path: Path) -> None:
    service = LocalDiskStorageService(str(tmp_path))
    source = tmp_path / "source.pdf"
    source.write_bytes(b"atomic-content" * 10_000)
    result = service.save_file("report.pdf", str(source), source.stat().st_size)
    assert result.ok and result.storage_id
    target = Path(service.path_for(result.storage_id or ""))
    assert target.read_bytes() == source.read_bytes()
    assert list(tmp_path.rglob("*.tmp")) == []
    assert service.delete(result.storage_id or "") is True
    assert not target.exists()


def test_transfer_limits_are_environment_configurable_and_capped_at_600_mib(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SUBMISSION_MAX_FILES", "7")
    monkeypatch.setenv("SUBMISSION_MAX_TOTAL_MB", "700")
    monkeypatch.setenv("SUBMISSION_MAX_REQUEST_MB", "600")
    monkeypatch.setenv("SUBMISSION_CHUNK_SIZE_MB", "2")
    limits = TransferLimits.from_env()
    assert limits.max_files == 7
    assert limits.total_bytes == 700 * 1024 * 1024
    assert limits.chunk_size == 2 * 1024 * 1024
    # 历史单件上限再大，也不能越过 600 MiB 请求边界。
    assert effective_total_bytes(limits, 800) == 600 * 1024 * 1024


def test_local_disk_timeout_leaves_no_target_or_temp_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import app.adapters.storage_service as storage_module

    source = tmp_path / "source.pdf"
    source.write_bytes(b"slow-write" * 100_000)
    service = LocalDiskStorageService(str(tmp_path))
    original_copy = storage_module.shutil.copyfileobj

    def slow_copy(source_stream, target_stream, length=0):
        time.sleep(0.3)
        return original_copy(source_stream, target_stream, length)

    monkeypatch.setattr(storage_module.shutil, "copyfileobj", slow_copy)
    started = time.monotonic()
    result = service.save_file(
        "slow.pdf",
        str(source),
        source.stat().st_size,
        timeout_seconds=0.05,
    )
    elapsed = time.monotonic() - started
    time.sleep(0.4)

    assert result.ok is False
    assert result.error_code == ErrorCode.STORAGE_TIMEOUT
    assert elapsed < 1.0
    assert list(tmp_path.iterdir()) == [source]


def test_stage_upload_cancellation_cleans_request_temp_directory(
    tmp_path: Path,
) -> None:
    class CancellingUpload:
        filename = "cancel.pdf"
        size = 2
        content_type = "application/pdf"

        def __init__(self) -> None:
            self.calls = 0

        async def read(self, _size: int) -> bytes:
            self.calls += 1
            if self.calls == 1:
                return b"x"
            raise asyncio.CancelledError

    temp_parent = tmp_path / "upload-stage"
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            stage_uploads(
                [CancellingUpload()],  # type: ignore[list-item]
                allowed_extensions=[".pdf"],
                max_file_bytes=10,
                limits=TransferLimits(chunk_size=1, upload_temp_dir=str(temp_parent)),
                total_limit_bytes=10,
            )
        )
    assert temp_parent.exists()
    assert list(temp_parent.iterdir()) == []


def test_local_disk_write_failure_removes_partial_and_temp_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import app.adapters.storage_service as storage_module

    source = tmp_path / "source.pdf"
    source.write_bytes(b"payload" * 1000)
    service = LocalDiskStorageService(str(tmp_path))

    def disk_full(source_stream, target_stream, length=0):
        target_stream.write(b"partial")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(storage_module.shutil, "copyfileobj", disk_full)
    result = service.save_file("failed.pdf", str(source), source.stat().st_size)

    assert result.ok is False
    assert result.error_code == ErrorCode.STORAGE_FAILED
    assert list(tmp_path.iterdir()) == [source]


def test_export_generator_close_removes_temporary_archive(tmp_path: Path) -> None:
    archive = tmp_path / "export.zip"
    archive.write_bytes(b"temporary archive")
    iterator = _iter_artifact(str(archive), chunk_size=4)
    assert next(iterator) == b"temp"
    iterator.close()
    assert not archive.exists()
