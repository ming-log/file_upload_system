"""附件保留期、引用复核、在途任务与失败重试的隔离测试。

只使用临时 SQLite、临时本地目录、Fake/MinIO mock；不访问真实业务库、MinIO、
SMTP 或项目运行数据。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.adapters.storage_service import LocalDiskStorageService, MinioStorageService
from app.db import create_all, create_db_engine, create_session_factory
from app.repository import Repository
from app.services.maintenance_service import (
    MaintenanceQueue,
    collect_storage_inventory,
    is_safe_storage_id,
    is_system_storage_id,
    run_inventory,
    run_pending_tasks,
)
from app.services.transfer_service import cleanup_storage_ids
from tests.support import seed_scene

NOW = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
NOW_TS = NOW.timestamp()


def _repo(tmp_path: Path) -> tuple[Repository, object]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'business.db'}")
    create_all(engine)
    session = create_session_factory(engine)()
    return Repository(session), engine


def _save_old_object(
    storage: LocalDiskStorageService,
    name: str,
    data: bytes,
    *,
    age_seconds: int = 7200,
) -> str:
    result = storage.save(name, data, prefix="2026/课程/学生")
    assert result.ok and result.storage_id
    path = Path(storage.path_for(result.storage_id))
    old = NOW_TS - age_seconds
    path.touch()
    os.utime(path, (old, old))
    return result.storage_id


def _add_submission(
    repo: Repository,
    *,
    student_id: str,
    assignment_id: str,
    storage_id: str,
    data: bytes,
    comment: str = "test",
) -> None:
    with repo.transaction():
        repo.create_submission(
            student_id=student_id,
            assignment_id=assignment_id,
            files=[
                {
                    "name": "report.pdf",
                    "size": len(data),
                    "type": ".pdf",
                    "storageId": storage_id,
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
            ],
            comment=comment,
            submitted_at=NOW.replace(tzinfo=None),
        )


def test_storage_id_safety_and_inventory_dry_run_then_confirmed_reclaim(tmp_path: Path) -> None:
    assert is_safe_storage_id("课程/学生/0123456789abcdef0123456789abcdef-report.pdf")
    assert not is_safe_storage_id("../outside")
    assert not is_safe_storage_id("/absolute")
    assert not is_safe_storage_id("a\\b")
    assert is_system_storage_id("课程/0123456789abcdef0123456789abcdef-report.pdf")
    assert not is_system_storage_id("课程/report.pdf")

    repo, engine = _repo(tmp_path)
    storage_dir = tmp_path / "storage"
    storage = LocalDiskStorageService(str(storage_dir))
    try:
        scene = seed_scene(repo, now=NOW.replace(tzinfo=None))
        referenced_data = b"referenced"
        referenced_id = _save_old_object(storage, "ref.pdf", referenced_data)
        _add_submission(
            repo,
            student_id=scene.student.id,
            assignment_id=scene.assignment.id,
            storage_id=referenced_id,
            data=referenced_data,
        )
        orphan_data = b"orphan"
        orphan_id = _save_old_object(storage, "orphan.pdf", orphan_data)
        young_data = b"young"
        young_id = _save_old_object(storage, "young.pdf", young_data, age_seconds=10)
        non_system = storage_dir / "2026" / "course-notes.txt"
        non_system.write_bytes(b"not ours")
        outside = tmp_path / "outside.pdf"
        outside.write_bytes(b"outside-root")
        symlink = storage_dir / "2026" / "outside-link.pdf"
        symlink.symlink_to(outside)
        queue = MaintenanceQueue(tmp_path / "maintenance" / "state.sqlite3")

        dry = run_inventory(
            repository=repo,
            storage=storage,
            queue=queue,
            retention_seconds=3600,
            execute=False,
            now=NOW_TS,
        )
        assert dry.dry_run
        assert dry.orphan_count == 2
        assert dry.eligible_count == 1
        assert dry.protected_count == 1
        assert not queue.path.exists()
        assert Path(storage.path_for(orphan_id)).exists()
        assert Path(storage.path_for(referenced_id)).exists()
        assert non_system.exists()
        assert outside.read_bytes() == b"outside-root"

        with pytest.raises(PermissionError):
            run_inventory(
                repository=repo,
                storage=storage,
                queue=queue,
                retention_seconds=3600,
                execute=True,
                confirm_delete=False,
                now=NOW_TS,
            )
        assert Path(storage.path_for(orphan_id)).exists()

        executed = run_inventory(
            repository=repo,
            storage=storage,
            queue=queue,
            retention_seconds=3600,
            execute=True,
            confirm_delete=True,
            now=NOW_TS,
        )
        assert executed.deleted == 1
        assert not Path(storage.path_for(orphan_id)).exists()
        assert Path(storage.path_for(referenced_id)).exists()
        assert Path(storage.path_for(young_id)).exists()
        assert non_system.read_bytes() == b"not ours"
        assert outside.read_bytes() == b"outside-root"
    finally:
        repo.session.close()
        engine.dispose()


def test_reference_recheck_and_in_flight_lease_prevent_deletion(tmp_path: Path) -> None:
    repo, engine = _repo(tmp_path)
    storage = LocalDiskStorageService(str(tmp_path / "storage"))
    queue = MaintenanceQueue(tmp_path / "state.sqlite3")
    try:
        scene = seed_scene(repo, now=NOW.replace(tzinfo=None))
        data = b"must-stay"
        storage_id = _save_old_object(storage, "stay.pdf", data)
        first = run_inventory(
            repository=repo,
            storage=storage,
            queue=queue,
            retention_seconds=60,
            execute=False,
            now=NOW_TS,
        )
        assert first.eligible_count == 1

        # A new submission appears after the first inventory but before deletion.
        _add_submission(
            repo,
            student_id=scene.student.id,
            assignment_id=scene.assignment.id,
            storage_id=storage_id,
            data=data,
            comment="new-reference",
        )
        second = run_inventory(
            repository=repo,
            storage=storage,
            queue=queue,
            retention_seconds=60,
            execute=True,
            confirm_delete=True,
            now=NOW_TS,
        )
        assert second.deleted == 0
        assert Path(storage.path_for(storage_id)).exists()
    finally:
        repo.session.close()
        engine.dispose()

    # Separate scene for lease behavior because deleting the submission above would
    # otherwise require a second fixture setup inside one test.
    repo2, engine2 = _repo(tmp_path / "second")
    storage2 = LocalDiskStorageService(str(tmp_path / "storage-second"))
    queue2 = MaintenanceQueue(tmp_path / "state-second.sqlite3")
    try:
        scene2 = seed_scene(repo2, now=NOW.replace(tzinfo=None))
        data2 = b"leased"
        leased_id = _save_old_object(storage2, "lease.pdf", data2)
        queue2.register_lease([leased_id], owner="upload-worker", ttl_seconds=600, now=NOW_TS)
        leased = run_inventory(
            repository=repo2,
            storage=storage2,
            queue=queue2,
            retention_seconds=60,
            execute=True,
            confirm_delete=True,
            now=NOW_TS,
        )
        assert leased.deleted == 0
        assert leased.protected_count == 1
        assert Path(storage2.path_for(leased_id)).exists()
        queue2.release_leases([leased_id], owner="upload-worker")
        after_release = run_inventory(
            repository=repo2,
            storage=storage2,
            queue=queue2,
            retention_seconds=60,
            execute=True,
            confirm_delete=True,
            now=NOW_TS,
        )
        assert after_release.deleted == 1
        assert not Path(storage2.path_for(leased_id)).exists()
    finally:
        repo2.session.close()
        engine2.dispose()


def test_cascade_delete_orphan_is_reclaimed_and_missing_reference_is_reported(tmp_path: Path) -> None:
    repo, engine = _repo(tmp_path)
    storage = LocalDiskStorageService(str(tmp_path / "storage"))
    queue = MaintenanceQueue(tmp_path / "state.sqlite3")
    try:
        scene = seed_scene(repo, now=NOW.replace(tzinfo=None))
        data = b"cascade"
        storage_id = _save_old_object(storage, "cascade.pdf", data)
        _add_submission(
            repo,
            student_id=scene.student.id,
            assignment_id=scene.assignment.id,
            storage_id=storage_id,
            data=data,
        )
        with repo.transaction():
            repo.delete_assignment(scene.assignment.id)
        report = run_inventory(
            repository=repo,
            storage=storage,
            queue=queue,
            retention_seconds=60,
            execute=True,
            confirm_delete=True,
            now=NOW_TS,
        )
        assert report.deleted == 1
        assert not Path(storage.path_for(storage_id)).exists()

        # New scene with a dangling database reference: report only, never delete.
        scene2 = seed_scene(
            repo,
            now=NOW.replace(tzinfo=None),
            teacher_account="teacher-second",
            student_id="student-second",
            student_email="student-second@example.com",
        )
        missing_id = "0123456789abcdef0123456789abcdef-missing.pdf"
        _add_submission(
            repo,
            student_id=scene2.student.id,
            assignment_id=scene2.assignment.id,
            storage_id=missing_id,
            data=b"metadata-only",
        )
        missing_report = run_inventory(
            repository=repo,
            storage=storage,
            queue=queue,
            retention_seconds=60,
            execute=True,
            confirm_delete=True,
            now=NOW_TS,
        )
        assert missing_report.missing_reference_count == 1
        assert missing_report.missing_references[0]["storageId"] == missing_id
        assert missing_report.deleted == 0
    finally:
        repo.session.close()
        engine.dispose()


class _FailOnceStorage(LocalDiskStorageService):
    def __init__(self, base_dir: str) -> None:
        super().__init__(base_dir)
        self.fail_next_delete = True
        self.delete_calls = 0

    def delete(self, storage_id: str) -> bool:
        self.delete_calls += 1
        if self.fail_next_delete:
            self.fail_next_delete = False
            return False
        return super().delete(storage_id)


def test_persistent_task_retry_survives_queue_reopen(tmp_path: Path) -> None:
    repo, engine = _repo(tmp_path)
    storage = _FailOnceStorage(str(tmp_path / "storage"))
    state = tmp_path / "maintenance.sqlite3"
    try:
        scene = seed_scene(repo, now=NOW.replace(tzinfo=None))
        assert scene.student.id
        data = b"retry"
        storage_id = _save_old_object(storage, "retry.pdf", data)
        queue = MaintenanceQueue(state)
        assert queue.enqueue_many([storage_id], reason="test-failure", now=NOW_TS) == 1

        first = run_pending_tasks(
            repository=repo,
            storage=storage,
            queue=queue,
            execute=True,
            confirm_delete=True,
            retention_seconds=60,
            now=NOW_TS,
        )
        assert first.claimed == 1
        assert first.retrying == 1
        assert Path(storage.path_for(storage_id)).exists()
        reopened = MaintenanceQueue(state)
        job = reopened.list_jobs(include_completed=True)[0]
        assert job["status"] == "retry"
        assert job["attempts"] == 1

        second = run_pending_tasks(
            repository=repo,
            storage=storage,
            queue=reopened,
            execute=True,
            confirm_delete=True,
            retention_seconds=60,
            now=NOW_TS + 120,
        )
        assert second.claimed == 1
        assert second.deleted == 1
        assert not Path(storage.path_for(storage_id)).exists()
        completed = reopened.list_jobs(include_completed=True)[0]
        assert completed["status"] == "completed"
    finally:
        repo.session.close()
        engine.dispose()


def test_transfer_cleanup_failure_is_queued_in_standalone_state_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state.sqlite3"
    monkeypatch.setenv("MAINTENANCE_STATE_DB", str(state))
    storage = LocalDiskStorageService(str(tmp_path / "storage"))
    result = storage.save("queued.pdf", b"queued")
    assert result.ok and result.storage_id
    storage_id = result.storage_id
    assert storage.delete(storage_id) is True

    class NoDelete:
        def delete(self, _storage_id: str) -> bool:
            return False

    failed = asyncio.run(
        cleanup_storage_ids(NoDelete(), [storage_id], reason="unit-compensation-failure")
    )
    assert failed == [storage_id]
    jobs = MaintenanceQueue(state).list_jobs(include_completed=True)
    assert len(jobs) == 1
    assert jobs[0]["storageId"] == storage_id
    assert jobs[0]["status"] == "pending"


def test_minio_inventory_uses_bucket_scope_and_confirmed_delete(tmp_path: Path) -> None:
    repo, engine = _repo(tmp_path)
    try:
        seed_scene(repo, now=NOW.replace(tzinfo=None))
        storage_id = "课程/0123456789abcdef0123456789abcdef-minio.pdf"
        old = datetime(2026, 12, 1, tzinfo=timezone.utc)
        minio = MinioStorageService(
            endpoint="localhost:9000",
            access_key="test-only",
            secret_key="test-only",
            bucket="test-bucket",
            secure=False,
        )
        client = MagicMock()
        item = SimpleNamespace(
            object_name=storage_id,
            size=11,
            last_modified=old,
            etag="etag",
        )
        client.list_objects.return_value = [item]
        with patch.object(minio, "_get_client", return_value=client):
            inventory = collect_storage_inventory(minio, now=NOW_TS)
            assert inventory.backend == "minio"
            assert storage_id in inventory.objects
            queue = MaintenanceQueue(tmp_path / "minio-state.sqlite3")
            report = run_inventory(
                repository=repo,
                storage=minio,
                queue=queue,
                retention_seconds=60,
                execute=True,
                confirm_delete=True,
                now=NOW_TS,
            )
            assert report.deleted == 1
            client.remove_object.assert_called_once_with("test-bucket", storage_id)
    finally:
        repo.session.close()
        engine.dispose()
