"""归档包与通用孤儿维护、离线备份/恢复的边界测试。"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.adapters.storage_service import LocalDiskStorageService
from app.db import create_all, create_db_engine, create_session_factory
from app.models import AssignmentArchive
from app.repository import Repository
from app.services.archive_package import build_verified_archive, capture_snapshot
from app.services.maintenance_backup import (
    BackupError,
    backup_create,
    backup_restore,
    backup_verify,
)
from app.services.maintenance_service import MaintenanceQueue, run_inventory
from tests.support import seed_scene

NOW = datetime(2026, 12, 15, 4, 0, tzinfo=timezone.utc)
NOW_TS = NOW.timestamp()


def _prepare_database(tmp_path: Path) -> tuple[Repository, object]:
    database = tmp_path / "business.db"
    engine = create_db_engine(f"sqlite+pysqlite:///{database}")
    create_all(engine)
    session = create_session_factory(engine)()
    return Repository(session), engine


def _old_object(storage: LocalDiskStorageService, name: str, data: bytes, *, old: bool = True) -> str:
    saved = storage.save(name, data, prefix="课程/作业")
    assert saved.ok and saved.storage_id
    if old:
        timestamp = NOW_TS - 7200
        os.utime(storage.path_for(saved.storage_id), (timestamp, timestamp))
    return saved.storage_id


def _seed_archived_scene(
    tmp_path: Path,
) -> tuple[Repository, object, LocalDiskStorageService, dict[str, object], str, str]:
    repo, engine = _prepare_database(tmp_path)
    storage = LocalDiskStorageService(str(tmp_path / "storage"))
    scene = seed_scene(repo, now=NOW.replace(tzinfo=None))
    payload = "归档正文".encode("utf-8")
    original_id = _old_object(storage, "报告.pdf", payload)
    with repo.transaction():
        repo.create_submission(
            student_id=scene.student.id,
            assignment_id=scene.assignment.id,
            files=[
                {
                    "name": "报告.pdf",
                    "size": len(payload),
                    "type": ".pdf",
                    "storageId": original_id,
                    "sha256": hashlib.sha256(payload).hexdigest(),
                }
            ],
            comment="归档后原件可清理",
            submitted_at=NOW.replace(tzinfo=None),
        )
    snapshot = capture_snapshot(repo, scene.assignment.id)
    built = build_verified_archive(storage, snapshot, "attempt-maintenance", lambda _value: None)
    archive_id = str(built["storage_id"])
    archive_path = Path(storage.path_for(archive_id))
    timestamp = NOW_TS - 7200
    os.utime(archive_path, (timestamp, timestamp))

    with repo.transaction():
        repo.session.add(
            AssignmentArchive(
                id="archive-record-1",
                assignment_id=scene.assignment.id,
                course_id=scene.course.id,
                teacher_id=scene.teacher.id,
                status="ready",
                progress=100,
                assignment_title=scene.assignment.title,
                course_name=scene.course.name,
                teacher_name=scene.teacher.name or "",
                storage_id=archive_id,
                filename=str(built["filename"]),
                sha256=str(built["sha256"]),
                archive_size=int(built["archive_size"]),
                original_size=int(built["original_size"]),
                file_count=int(built["file_count"]),
                archived_at=NOW.replace(tzinfo=None),
                cleanup_status="pending",
                snapshot_json=json.dumps(snapshot, ensure_ascii=False),
                created_at=NOW.replace(tzinfo=None),
                updated_at=NOW.replace(tzinfo=None),
            )
        )
    return repo, engine, storage, built, archive_id, original_id


def test_inventory_protects_archive_and_archived_original_but_reclaims_true_orphan(
    tmp_path: Path,
) -> None:
    repo, engine, storage, _built, archive_id, original_id = _seed_archived_scene(tmp_path)
    orphan_id = _old_object(storage, "orphan.pdf", b"orphan")
    queue = MaintenanceQueue(tmp_path / "state.sqlite3")
    try:
        report = run_inventory(
            repository=repo,
            storage=storage,
            queue=queue,
            retention_seconds=60,
            execute=True,
            confirm_delete=True,
            now=NOW_TS,
        )
        assert report.archive_reference_count == 1
        assert report.archived_original_count == 1
        assert report.deleted == 1
        assert Path(storage.path_for(archive_id)).exists()
        assert Path(storage.path_for(original_id)).exists()
        assert not Path(storage.path_for(orphan_id)).exists()

        # 模拟归档所有者已经逐个清理原件；通用盘点不得把它误报成缺失或去动归档包。
        Path(storage.path_for(original_id)).unlink()
        second = run_inventory(
            repository=repo,
            storage=storage,
            queue=queue,
            retention_seconds=60,
            execute=False,
            now=NOW_TS + 10,
        )
        assert second.missing_reference_count == 0
        assert Path(storage.path_for(archive_id)).exists()
    finally:
        repo.session.close()
        engine.dispose()


def test_backup_includes_package_and_tolerates_cleaned_original_then_restores(
    tmp_path: Path,
) -> None:
    repo, engine, storage, built, archive_id, original_id = _seed_archived_scene(tmp_path)
    database = tmp_path / "business.db"
    Path(storage.path_for(original_id)).unlink()
    backup = tmp_path / "backup" / "snapshot"
    try:
        created = backup_create(
            database_path=database,
            storage=storage,
            output_dir=backup,
            confirm_quiesced=True,
            now=NOW_TS,
        )
        assert created["attachmentCount"] == 0
        assert created["archiveCount"] == 1
        manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["attachments"]["excludedArchivedOriginalIds"] == [original_id]
        assert manifest["archives"]["files"][0]["storageId"] == archive_id
        assert manifest["archives"]["files"][0]["sha256"] == built["sha256"]

        verified = backup_verify(backup)
        assert verified.archive_count == 1
        assert verified.excluded_archived_original_count == 1
        assert verified.expected_storage_ids == {archive_id}

        restored_target = tmp_path / "restore" / "isolated"
        restored = backup_restore(
            backup_dir=backup,
            target_dir=restored_target,
            confirm_isolated_restore=True,
            now=NOW_TS,
        )
        assert restored["archiveCount"] == 1
        restored_storage = LocalDiskStorageService(str(restored_target / "storage"))
        assert restored_storage.load(archive_id) is not None
        assert restored_storage.load(original_id) is None

        archive_copy = next((backup / "archives").iterdir())
        with archive_copy.open("ab") as handle:
            handle.write(b"tamper")
        with pytest.raises(BackupError, match="校验失败"):
            backup_verify(backup)
    finally:
        repo.session.close()
        engine.dispose()
