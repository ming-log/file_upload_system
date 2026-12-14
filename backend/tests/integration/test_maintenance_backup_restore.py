"""SQLite backup API + 附件摘要的离线备份和隔离恢复演练。

所有数据库、附件、维护状态和恢复目录均在 pytest 临时目录中合成；测试不会读取
项目 ``.env``，不会连接生产数据库/SMTP/MinIO，也不会覆盖任何现存目标。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.adapters.storage_service import LocalDiskStorageService
from app.db import create_all, create_db_engine, create_session_factory
from app.maintenance import main as maintenance_main
from app.repository import Repository
from app.services.maintenance_backup import (
    BackupError,
    backup_create,
    backup_restore,
    backup_verify,
)
from tests.support import seed_scene

NOW = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)


def _seed_backup_scene(tmp_path: Path) -> tuple[Path, LocalDiskStorageService, str, bytes]:
    root = tmp_path / "source"
    root.mkdir()
    database = root / "homework.db"
    engine = create_db_engine(f"sqlite+pysqlite:///{database}")
    create_all(engine)
    session = create_session_factory(engine)()
    repo = Repository(session)
    storage = LocalDiskStorageService(str(root / "uploaded_files"))
    try:
        scene = seed_scene(repo, now=NOW.replace(tzinfo=None))
        payload = b"backup-payload" * 4096
        saved = storage.save("report.pdf", payload, prefix="课程/作业/学生")
        assert saved.ok and saved.storage_id
        storage_id = saved.storage_id
        with repo.transaction():
            repo.create_submission(
                student_id=scene.student.id,
                assignment_id=scene.assignment.id,
                files=[
                    {
                        "name": "report.pdf",
                        "size": len(payload),
                        "type": ".pdf",
                        "storageId": storage_id,
                        "sha256": hashlib.sha256(payload).hexdigest(),
                    }
                ],
                comment="备份演练",
                submitted_at=NOW.replace(tzinfo=None),
            )
    finally:
        session.close()
        engine.dispose()
    return database, storage, storage_id, payload


def _create_backup(
    tmp_path: Path,
) -> tuple[Path, Path, LocalDiskStorageService, str, bytes]:
    database, storage, storage_id, payload = _seed_backup_scene(tmp_path)
    backup = tmp_path / "backups" / "snapshot-01"
    result = backup_create(
        database_path=database,
        storage=storage,
        output_dir=backup,
        confirm_quiesced=True,
        now=NOW.timestamp(),
    )
    assert result["status"] == "created"
    return backup, database, storage, storage_id, payload


def test_backup_verify_and_isolated_restore_round_trip(tmp_path: Path) -> None:
    backup, database, source_storage, storage_id, payload = _create_backup(tmp_path)
    verification = backup_verify(backup)
    assert verification.integrity == "ok"
    assert verification.foreign_key_violations == 0
    assert verification.attachment_count == 1
    assert verification.submission_count == 1

    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    attachment_entry = manifest["attachments"]["files"][0]
    assert attachment_entry["storageId"] == storage_id
    assert attachment_entry["bytes"] == len(payload)
    assert attachment_entry["sha256"] == hashlib.sha256(payload).hexdigest()
    sums = (backup / "SHA256SUMS").read_text(encoding="ascii")
    assert manifest["database"]["sha256"] in sums
    assert attachment_entry["sha256"] in sums

    # Remove source objects after backup; restore must use only the authenticated copy.
    assert source_storage.delete(storage_id)
    assert not Path(source_storage.path_for(storage_id)).exists()

    target = tmp_path / "restore" / "isolated-01"
    restored = backup_restore(
        backup_dir=backup,
        target_dir=target,
        confirm_isolated_restore=True,
        now=NOW.timestamp(),
    )
    assert restored["status"] == "restored"
    assert target.is_dir()
    restored_storage = LocalDiskStorageService(str(target / "storage"))
    assert restored_storage.load(storage_id) == payload

    connection = sqlite3.connect(target / "database.sqlite3")
    try:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT COUNT(*) FROM submissions").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 2
    finally:
        connection.close()
    assert (target / "restore-manifest.json").is_file()

    # Explicit target protection: an existing directory is never overwritten.
    sentinel = target / "sentinel.txt"
    sentinel.write_text("keep", encoding="utf-8")
    with pytest.raises(BackupError, match="拒绝覆盖"):
        backup_restore(
            backup_dir=backup,
            target_dir=target,
            confirm_isolated_restore=True,
        )
    assert sentinel.read_text(encoding="utf-8") == "keep"

    # The source database is not modified by backup/restore operations.
    assert database.is_file()


def test_backup_refuses_missing_attachment_and_cleans_partial_output(tmp_path: Path) -> None:
    database, storage, storage_id, _payload = _seed_backup_scene(tmp_path)
    assert storage.delete(storage_id)
    output = tmp_path / "backups" / "incomplete"
    with pytest.raises(BackupError, match="附件缺失"):
        backup_create(
            database_path=database,
            storage=storage,
            output_dir=output,
            confirm_quiesced=True,
        )
    assert not output.exists()
    assert not list(output.parent.glob(".incomplete.backup-*"))


def test_backup_verification_failure_leaves_restore_target_absent(tmp_path: Path) -> None:
    backup, _database, _storage, _storage_id, _payload = _create_backup(tmp_path)
    attachment = next((backup / "attachments").iterdir())
    with attachment.open("ab") as handle:
        handle.write(b"tampered")

    with pytest.raises(BackupError, match="校验失败"):
        backup_verify(backup)
    target = tmp_path / "restore" / "must-not-exist"
    with pytest.raises(BackupError, match="校验失败"):
        backup_restore(
            backup_dir=backup,
            target_dir=target,
            confirm_isolated_restore=True,
        )
    assert not target.exists()


def test_backup_requires_explicit_confirmations_and_never_overwrites_output(tmp_path: Path) -> None:
    database, storage, _storage_id, _payload = _seed_backup_scene(tmp_path)
    output = tmp_path / "backups" / "snapshot"
    with pytest.raises(BackupError, match="暂停业务写入"):
        backup_create(
            database_path=database,
            storage=storage,
            output_dir=output,
            confirm_quiesced=False,
        )
    assert not output.exists()

    backup_create(
        database_path=database,
        storage=storage,
        output_dir=output,
        confirm_quiesced=True,
    )
    original = (output / "manifest.json").read_bytes()
    with pytest.raises(BackupError, match="拒绝覆盖"):
        backup_create(
            database_path=database,
            storage=storage,
            output_dir=output,
            confirm_quiesced=True,
        )
    assert (output / "manifest.json").read_bytes() == original

    target = tmp_path / "restore" / "without-confirmation"
    with pytest.raises(BackupError, match="全新隔离目录"):
        backup_restore(backup_dir=output, target_dir=target, confirm_isolated_restore=False)
    assert not target.exists()


def test_cli_verify_path_is_usable(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    backup, _database, _storage, _storage_id, _payload = _create_backup(tmp_path)
    maintenance_main(["backup", "verify", "--backup", str(backup)])
    output = capsys.readouterr().out
    payload = json.loads(output)
    assert payload["verified"] is True
    assert payload["attachmentCount"] == 1
    assert payload["integrity"] == "ok"


def test_cli_inventory_backup_and_restore_paths_are_usable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    database, storage, storage_id, payload = _seed_backup_scene(tmp_path)
    state = tmp_path / "maintenance" / "state.sqlite3"
    maintenance_main(
        [
            "inventory",
            "--database",
            str(database),
            "--storage-backend",
            "local",
            "--storage-dir",
            storage.base_dir,
            "--state-db",
            str(state),
            "--retention-seconds",
            "3600",
        ]
    )
    inventory = json.loads(capsys.readouterr().out)
    assert inventory["mode"] == "dry-run"
    assert inventory["objectCount"] == 1
    assert inventory["referencedCount"] == 1
    assert not state.exists()

    backup = tmp_path / "cli-backup"
    maintenance_main(
        [
            "backup",
            "create",
            "--database",
            str(database),
            "--storage-backend",
            "local",
            "--storage-dir",
            storage.base_dir,
            "--output",
            str(backup),
            "--confirm-quiesced",
        ]
    )
    created = json.loads(capsys.readouterr().out)
    assert created["status"] == "created"

    target = tmp_path / "cli-restore"
    maintenance_main(
        [
            "backup",
            "restore",
            "--backup",
            str(backup),
            "--target",
            str(target),
            "--confirm-isolated-restore",
        ]
    )
    restored = json.loads(capsys.readouterr().out)
    assert restored["status"] == "restored"
    assert LocalDiskStorageService(str(target / "storage")).load(storage_id) == payload
