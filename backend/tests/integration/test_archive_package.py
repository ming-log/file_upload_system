"""严格归档包快照、ZIP64 生成与正式存储回读测试。

所有对象均在 pytest 临时 SQLite/LocalDisk 中创建；不访问真实数据库、MinIO、
SMTP 或线上存储。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.adapters.storage_service import LocalDiskStorageService
from app.db import create_all, create_db_engine, create_session_factory
from app.repository import Repository
from app.services.archive_package import (
    ArchivePackageError,
    ZSTD_MAGIC,
    build_verified_archive,
    capture_snapshot,
    stream_tar_zst_as_zip,
    verify_stored_archive,
)
from tests.support import seed_scene

NOW = datetime(2026, 12, 15, 4, 0, tzinfo=timezone.utc)


def _repo(tmp_path: Path) -> tuple[Repository, object]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'business.db'}")
    create_all(engine)
    session = create_session_factory(engine)()
    return Repository(session), engine


def _add_submission(
    repo: Repository,
    *,
    student_id: str,
    assignment_id: str,
    files: list[tuple[str, bytes]],
    comment: str,
    storage: LocalDiskStorageService,
) -> list[dict[str, object]]:
    metadata: list[dict[str, object]] = []
    for name, payload in files:
        saved = storage.save(name, payload, prefix="课程/作业/学生")
        assert saved.ok and saved.storage_id
        metadata.append(
            {
                "name": name,
                "size": len(payload),
                "type": Path(name).suffix,
                "storageId": saved.storage_id,
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
        )
    with repo.transaction():
        repo.create_submission(
            student_id=student_id,
            assignment_id=assignment_id,
            files=metadata,
            comment=comment,
            submitted_at=NOW.replace(tzinfo=None),
        )
    return metadata


def test_snapshot_is_stable_complete_and_handles_duplicate_chinese_names(tmp_path: Path) -> None:
    repo, engine = _repo(tmp_path)
    storage = LocalDiskStorageService(str(tmp_path / "storage"))
    try:
        scene = seed_scene(repo, now=NOW.replace(tzinfo=None))
        with repo.transaction():
            second_student = repo.create_user(
                role="student",
                account="student-two",
                name=scene.student.name,
                email="student-two@example.com",
                password="test-pass",
                student_id="student-two",
                class_id=scene.clazz.id,
            )
        payload = "中文内容".encode("utf-8")
        metadata = _add_submission(
            repo,
            student_id=scene.student.id,
            assignment_id=scene.assignment.id,
            files=[("报告.pdf", payload), ("报告.pdf", payload + b"-2")],
            comment="=SUM(A1:A2) 备注",
            storage=storage,
        )

        snapshot = capture_snapshot(repo, scene.assignment.id)
        snapshot_again = capture_snapshot(repo, scene.assignment.id)
        assert snapshot == snapshot_again
        assert json.loads(json.dumps(snapshot, ensure_ascii=False, sort_keys=True)) == snapshot
        assert [item["storageId"] for item in snapshot["files"]] == sorted(
            item["storageId"] for item in snapshot["files"]
        )
        assert snapshot["summary"]["rosterCount"] == 2
        assert snapshot["summary"]["submittedStudentCount"] == 1
        assert snapshot["summary"]["unsubmittedStudentCount"] == 1
        assert snapshot["unsubmitted"][0]["studentId"] == second_student.id

        progress: list[int] = []
        built = build_verified_archive(
            storage,
            snapshot,
            "attempt-stable",
            progress.append,
        )
        assert progress[0] == 0
        assert progress[-1] == 100
        assert built["file_count"] == 2
        assert built["original_size"] == sum(len(value) for _, value in [("", payload), ("", payload + b"-2")])
        assert built["storage_id"].startswith("archives/attempt-stable/")
        assert built["manifest"]["snapshot"]["submissions"][0]["comment"] == "=SUM(A1:A2) 备注"
        assert verify_stored_archive(storage, built["storage_id"], built["sha256"])

        archive_path = Path(storage.path_for(built["storage_id"]))
        assert built["storage_id"].endswith(".tar.zst")
        assert built["filename"].endswith(".zip")
        assert archive_path.read_bytes().startswith(ZSTD_MAGIC)
        with open(archive_path, "rb") as raw_archive:
            zip_payload = b"".join(stream_tar_zst_as_zip(raw_archive))
        with zipfile.ZipFile(io.BytesIO(zip_payload)) as zf:
            names = zf.namelist()
            assert "作业说明.txt" in names
            assert "全班提交情况.csv" in names
            assert "未交名单.csv" in names
            attachment_names = [name for name in names if name.startswith("附件/")]
            assert len(attachment_names) == 2
            assert len(set(name.casefold() for name in attachment_names)) == 2
            assert any("(2).pdf" in name for name in attachment_names)
            manifest = json.loads(zf.read("manifest.json"))
            assert manifest["summary"]["fileCount"] == 2
            roster_csv = zf.read("全班提交情况.csv").decode("utf-8-sig")
            unsubmitted_csv = zf.read("未交名单.csv").decode("utf-8-sig")
            assert "未提交" in roster_csv
            assert "student-two" in unsubmitted_csv
            assert "'=SUM(A1:A2)" in roster_csv

        # 原件仍完整；归档生成函数没有删除权限。
        for item in metadata:
            assert storage.load(str(item["storageId"])) is not None

        archive_path.write_bytes(archive_path.read_bytes()[:-1] + b"x")
        assert not verify_stored_archive(storage, built["storage_id"], built["sha256"])
    finally:
        repo.session.close()
        engine.dispose()


def test_no_submission_still_archives_complete_roster(tmp_path: Path) -> None:
    repo, engine = _repo(tmp_path)
    storage = LocalDiskStorageService(str(tmp_path / "storage"))
    try:
        scene = seed_scene(repo, now=NOW.replace(tzinfo=None))
        snapshot = capture_snapshot(repo, scene.assignment.id)
        assert snapshot["files"] == []
        assert snapshot["summary"]["rosterCount"] == 1
        assert snapshot["summary"]["unsubmittedStudentCount"] == 1

        built = build_verified_archive(storage, snapshot, "empty-attempt", lambda _value: None)
        assert built["file_count"] == 0
        assert built["original_size"] == 0
        assert verify_stored_archive(storage, built["storage_id"], built["sha256"])
        archive_path = Path(storage.path_for(built["storage_id"]))
        assert archive_path.read_bytes().startswith(ZSTD_MAGIC)
        with open(archive_path, "rb") as raw_archive:
            zip_payload = b"".join(stream_tar_zst_as_zip(raw_archive))
        with zipfile.ZipFile(io.BytesIO(zip_payload)) as zf:
            assert "全班提交情况.csv" in zf.namelist()
            assert "未交名单.csv" in zf.namelist()
            assert json.loads(zf.read("manifest.json"))["files"] == [
                entry
                for entry in json.loads(zf.read("manifest.json"))["files"]
                if entry["kind"] != "attachment"
            ]
    finally:
        repo.session.close()
        engine.dispose()


def test_missing_or_corrupt_original_fails_without_deleting_originals(tmp_path: Path) -> None:
    repo, engine = _repo(tmp_path)
    storage = LocalDiskStorageService(str(tmp_path / "storage"))
    try:
        scene = seed_scene(repo, now=NOW.replace(tzinfo=None))
        metadata = _add_submission(
            repo,
            student_id=scene.student.id,
            assignment_id=scene.assignment.id,
            files=[("missing.pdf", b"must-stay")],
            comment="缺件测试",
            storage=storage,
        )
        original_id = str(metadata[0]["storageId"])
        original_path = Path(storage.path_for(original_id))
        snapshot = capture_snapshot(repo, scene.assignment.id)

        original_path.write_bytes(b"corrupted-content")
        with pytest.raises(ArchivePackageError):
            build_verified_archive(storage, snapshot, "corrupt-attempt", lambda _value: None)
        assert original_path.exists()
        assert not any(
            path.relative_to(storage.base_dir).as_posix().startswith("archives/")
            for path in Path(storage.base_dir).rglob("*")
            if path.is_file()
        )

        original_path.unlink()
        with pytest.raises(ArchivePackageError):
            build_verified_archive(storage, snapshot, "missing-attempt", lambda _value: None)
        assert not any(
            path.relative_to(storage.base_dir).as_posix().startswith("archives/")
            for path in Path(storage.base_dir).rglob("*")
            if path.is_file()
        )
    finally:
        repo.session.close()
        engine.dispose()


def test_capacity_guard_rejects_before_reading_originals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, engine = _repo(tmp_path)
    storage = LocalDiskStorageService(str(tmp_path / "storage"))
    try:
        scene = seed_scene(repo, now=NOW.replace(tzinfo=None))
        _add_submission(
            repo,
            student_id=scene.student.id,
            assignment_id=scene.assignment.id,
            files=[("large.pdf", b"payload")],
            comment="capacity",
            storage=storage,
        )
        snapshot = capture_snapshot(repo, scene.assignment.id)
        monkeypatch.setenv("ARCHIVE_MAX_BYTES", "1")
        with pytest.raises(ArchivePackageError, match="配置上限"):
            build_verified_archive(storage, snapshot, "small-limit", lambda _value: None)
        assert snapshot["files"]
    finally:
        repo.session.close()
        engine.dispose()


class _CorruptArchiveReadbackStorage(LocalDiskStorageService):
    def open_stream(self, storage_id: str):
        if storage_id.startswith("archives/"):
            import io

            return io.BytesIO(b"not-a-valid-zip")
        return super().open_stream(storage_id)


def test_formal_storage_readback_failure_removes_only_candidate(tmp_path: Path) -> None:
    repo, engine = _repo(tmp_path)
    storage = _CorruptArchiveReadbackStorage(str(tmp_path / "storage"))
    try:
        scene = seed_scene(repo, now=NOW.replace(tzinfo=None))
        metadata = _add_submission(
            repo,
            student_id=scene.student.id,
            assignment_id=scene.assignment.id,
            files=[("keep.pdf", b"original-must-stay")],
            comment="formal-readback",
            storage=storage,
        )
        original_id = str(metadata[0]["storageId"])
        snapshot = capture_snapshot(repo, scene.assignment.id)
        progress: list[int] = []
        with pytest.raises(ArchivePackageError, match="回读校验失败"):
            build_verified_archive(storage, snapshot, "corrupt-readback", progress.append)
        assert progress[-1] < 100
        assert storage.load(original_id) == b"original-must-stay"
        assert not any(
            path.relative_to(storage.base_dir).as_posix().startswith("archives/")
            for path in Path(storage.base_dir).rglob("*")
            if path.is_file()
        )
    finally:
        repo.session.close()
        engine.dispose()


def test_local_atomic_writer_never_publishes_partial_candidate(tmp_path: Path) -> None:
    storage = LocalDiskStorageService(str(tmp_path / "storage"))
    with pytest.raises(RuntimeError, match="producer-failed"):
        with storage.open_writer(
            "候选.zip",
            prefix="archives/attempt",
            content_type="application/zip",
        ) as writer:
            assert writer.write(b"partial") == len(b"partial")
            raise RuntimeError("producer-failed")

    archive_files = [
        path
        for path in Path(storage.base_dir).rglob("*")
        if path.is_file()
    ]
    assert archive_files == []


def test_minio_streaming_writer_uploads_staging_then_copies_to_final() -> None:
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from app.adapters.storage_service import MinioStorageService

    service = MinioStorageService(
        endpoint="localhost:9000",
        access_key="test-only",
        secret_key="test-only",
        bucket="test-archive",
        secure=False,
    )
    client = MagicMock()
    client.bucket_exists.return_value = True
    uploaded: list[bytes] = []

    def consume_put_object(_bucket, _key, data, *args, **kwargs):
        del args, kwargs
        chunks: list[bytes] = []
        while True:
            block = data.read(1024 * 1024)
            if not block:
                break
            chunks.append(block)
        uploaded.append(b"".join(chunks))
        return object()

    client.put_object.side_effect = consume_put_object
    client.stat_object.return_value = SimpleNamespace(size=123)
    with patch.object(service, "_get_client", return_value=client):
        assert service.object_size("归档.zip") == 123
        with service.open_writer(
            "归档.zip",
            prefix="archives/attempt",
            content_type="application/zip",
        ) as writer:
            writer.write(b"PK\x03\x04streamed")
        assert writer.storage_id
        assert writer.storage_id.startswith("archives/attempt/")

    assert uploaded == [b"PK\x03\x04streamed"]
    client.copy_object.assert_called_once()
    copied_final = client.copy_object.call_args.args[1]
    assert copied_final == writer.storage_id


def test_minio_unknown_capacity_uses_same_disk_output_and_readback_peak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import types

    import app.services.archive_package as archive_package
    from app.adapters.storage_service import MinioStorageService

    storage = MinioStorageService(
        endpoint="localhost:9000",
        access_key="test-only",
        secret_key="test-only",
        bucket="test-archive",
        secure=False,
    )
    assert storage.available_bytes() is None
    monkeypatch.setenv("ARCHIVE_TEMP_DIR", str(tmp_path / "archive-temp"))
    monkeypatch.setenv("ARCHIVE_CAPACITY_RESERVE_BYTES", "100")
    monkeypatch.setenv("ARCHIVE_MAX_BYTES", "1000")
    monkeypatch.setattr(
        archive_package.shutil,
        "disk_usage",
        lambda _path: types.SimpleNamespace(free=299),
    )
    with pytest.raises(ArchivePackageError, match="成品与回读副本峰值"):
        archive_package._check_capacity(storage, 100, streamed_writer=True)

    monkeypatch.setattr(
        archive_package.shutil,
        "disk_usage",
        lambda _path: types.SimpleNamespace(free=300),
    )
    archive_package._check_capacity(storage, 100, streamed_writer=True)


def test_first_build_refuses_same_disk_temp_peak_shortfall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import types

    import app.services.archive_package as archive_package

    repo, engine = _repo(tmp_path)
    storage = LocalDiskStorageService(str(tmp_path / "storage"))
    try:
        scene = seed_scene(repo, now=NOW.replace(tzinfo=None))
        metadata = _add_submission(
            repo,
            student_id=scene.student.id,
            assignment_id=scene.assignment.id,
            files=[("peak.pdf", b"original")],
            comment="same-disk-peak",
            storage=storage,
        )
        snapshot = capture_snapshot(repo, scene.assignment.id)
        estimated = archive_package._estimated_archive_bytes(snapshot)
        monkeypatch.setenv("ARCHIVE_TEMP_DIR", str(tmp_path / "storage" / ".archive-temp"))
        monkeypatch.setenv("ARCHIVE_CAPACITY_RESERVE_BYTES", "1024")
        monkeypatch.setattr(
            archive_package.shutil,
            "disk_usage",
            lambda _path: types.SimpleNamespace(free=estimated * 2 + 1023),
        )
        progress: list[int] = []
        with pytest.raises(ArchivePackageError, match="成品与回读副本峰值"):
            build_verified_archive(storage, snapshot, "peak-shortfall", progress.append)
        assert progress == []
        assert storage.load(str(metadata[0]["storageId"])) == b"original"
        assert not any(
            path.relative_to(storage.base_dir).as_posix().startswith("archives/")
            for path in Path(storage.base_dir).rglob("*")
            if path.is_file()
        )
    finally:
        repo.session.close()
        engine.dispose()


def test_cleanup_reverify_refuses_insufficient_temp_space_and_cleans_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import types

    import app.services.archive_package as archive_package

    repo, engine = _repo(tmp_path)
    storage = LocalDiskStorageService(str(tmp_path / "storage"))
    try:
        scene = seed_scene(repo, now=NOW.replace(tzinfo=None))
        metadata = _add_submission(
            repo,
            student_id=scene.student.id,
            assignment_id=scene.assignment.id,
            files=[("cleanup.pdf", b"cleanup-original")],
            comment="cleanup-reverify",
            storage=storage,
        )
        snapshot = capture_snapshot(repo, scene.assignment.id)
        built = build_verified_archive(storage, snapshot, "cleanup-reverify", lambda _v: None)
        verify_dir = tmp_path / "verify-temp"
        monkeypatch.setenv("ARCHIVE_TEMP_DIR", str(verify_dir))
        monkeypatch.setenv("ARCHIVE_CAPACITY_RESERVE_BYTES", "1024")
        monkeypatch.setattr(
            archive_package.shutil,
            "disk_usage",
            lambda _path: types.SimpleNamespace(
                free=int(built["archive_size"]) + 1023
            ),
        )
        assert not verify_stored_archive(storage, str(built["storage_id"]), str(built["sha256"]))
        assert storage.load(str(metadata[0]["storageId"])) == b"cleanup-original"
        assert not list(verify_dir.glob("archive-verify-*"))
    finally:
        repo.session.close()
        engine.dispose()


def test_cleanup_reverify_rejects_oversized_object_before_temp_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, engine = _repo(tmp_path)
    storage = LocalDiskStorageService(str(tmp_path / "storage"))
    try:
        scene = seed_scene(repo, now=NOW.replace(tzinfo=None))
        metadata = _add_submission(
            repo,
            student_id=scene.student.id,
            assignment_id=scene.assignment.id,
            files=[("oversize.pdf", b"oversize-original")],
            comment="oversize-guard",
            storage=storage,
        )
        snapshot = capture_snapshot(repo, scene.assignment.id)
        built = build_verified_archive(storage, snapshot, "oversize-baseline", lambda _v: None)
        verify_dir = tmp_path / "oversize-temp"
        monkeypatch.setenv("ARCHIVE_TEMP_DIR", str(verify_dir))
        monkeypatch.setenv("ARCHIVE_CAPACITY_RESERVE_BYTES", "0")
        monkeypatch.setenv("ARCHIVE_MAX_BYTES", str(int(built["archive_size"]) - 1))
        assert not verify_stored_archive(storage, str(built["storage_id"]), str(built["sha256"]))
        assert storage.load(str(metadata[0]["storageId"])) == b"oversize-original"
        assert not list(verify_dir.glob("archive-verify-*"))
    finally:
        repo.session.close()
        engine.dispose()


def test_tar_zst_solid_compression_beats_zip_and_transcodes_losslessly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, engine = _repo(tmp_path)
    storage = LocalDiskStorageService(str(tmp_path / "storage"))
    try:
        scene = seed_scene(repo, now=NOW.replace(tzinfo=None))
        # 构造一份内部非简单重复、但全班共用的真实风格代码/实验报告模板（约 35 KiB）。
        template_code = "\n".join(
            f"def step_{line:04d}(x_{line:04d}: int, scale_{line:04d}: float = {line * 0.137:.4f}) -> float:\n"
            f"    # 实验步骤 {line:04d}：说明文本与公式推导记录 ({hashlib.sha1(str(line).encode()).hexdigest()[:12]})\n"
            f"    return (x_{line:04d} + {line}) * scale_{line:04d}\n"
            for line in range(220)
        )
        students = [scene.student]
        with repo.transaction():
            for idx in range(2, 13):
                students.append(
                    repo.create_user(
                        role="student",
                        account=f"stu-{idx:02d}",
                        name=f"学生{idx:02d}",
                        email=f"stu-{idx:02d}@example.com",
                        password="test-pass",
                        student_id=f"202600{idx:02d}",
                        class_id=scene.clazz.id,
                    )
                )
        for idx, student in enumerate(students, start=1):
            code = f"# student {idx}\n{template_code}\nprint(solve([{idx}, {idx + 1}]))\n"
            _add_submission(
                repo,
                student_id=student.id,
                assignment_id=scene.assignment.id,
                files=[("main.py", code.encode("utf-8"))],
                comment=f"第{idx}份提交",
                storage=storage,
            )

        snapshot = capture_snapshot(repo, scene.assignment.id)
        monkeypatch.setenv("ARCHIVE_STORAGE_FORMAT", "zip")
        zip_built = build_verified_archive(storage, snapshot, "format-zip", lambda _v: None)
        assert zip_built["storage_id"].endswith(".zip")
        assert verify_stored_archive(storage, zip_built["storage_id"], zip_built["sha256"])

        monkeypatch.setenv("ARCHIVE_STORAGE_FORMAT", "tar.zst")
        zst_built = build_verified_archive(storage, snapshot, "format-zst", lambda _v: None)
        assert zst_built["storage_id"].endswith(".tar.zst")
        assert zst_built["filename"].endswith(".zip")
        assert verify_stored_archive(storage, zst_built["storage_id"], zst_built["sha256"])

        # 固实 Zstandard 对跨学生重复代码/模板应显著小于逐文件压缩的 ZIP。
        assert zst_built["archive_size"] < zip_built["archive_size"] * 0.35

        # 下载实时转码后的标准 ZIP 与原 ZIP 成员内容完全一致（除时间戳/manifest.storageFormat 外）。
        zst_path = Path(storage.path_for(zst_built["storage_id"]))
        zip_path = Path(storage.path_for(zip_built["storage_id"]))
        with open(zst_path, "rb") as raw_stream:
            transcoded_zip = b"".join(stream_tar_zst_as_zip(raw_stream))
        with zipfile.ZipFile(io.BytesIO(transcoded_zip)) as tz, zipfile.ZipFile(zip_path) as oz:
            assert set(tz.namelist()) == set(oz.namelist())
            for name in oz.namelist():
                if name in {"manifest.json", "作业说明.txt"}:
                    continue
                assert tz.read(name) == oz.read(name)
    finally:
        repo.session.close()
        engine.dispose()


def test_tar_zst_verification_rejects_symlink_and_truncated_stream(
    tmp_path: Path,
) -> None:
    from app.services import archive_package

    bad_path = tmp_path / "symlink.tar.zst"
    with open(bad_path, "wb") as raw:
        with archive_package._open_zstd_writer(raw, level=3) as zstd_writer:
            with tarfile.open(fileobj=zstd_writer, mode="w|", format=tarfile.PAX_FORMAT) as tf:
                link = tarfile.TarInfo(name="附件/evil-link")
                link.type = tarfile.SYMTYPE
                link.linkname = "/etc/passwd"
                tf.addfile(link)
    assert not archive_package._verify_materialized_archive(str(bad_path))

    repo, engine = _repo(tmp_path)
    storage = LocalDiskStorageService(str(tmp_path / "storage"))
    try:
        scene = seed_scene(repo, now=NOW.replace(tzinfo=None))
        _add_submission(
            repo,
            student_id=scene.student.id,
            assignment_id=scene.assignment.id,
            files=[("code.py", b"print('hello')\n" * 500)],
            comment="",
            storage=storage,
        )
        snapshot = capture_snapshot(repo, scene.assignment.id)
        built = build_verified_archive(storage, snapshot, "truncate-check", lambda _v: None)
        path = Path(storage.path_for(built["storage_id"]))
        truncated = path.read_bytes()[:-16]
        path.write_bytes(truncated)
        truncated_sha = hashlib.sha256(truncated).hexdigest()
        assert not verify_stored_archive(storage, built["storage_id"], truncated_sha)
    finally:
        repo.session.close()
        engine.dispose()
