"""灾备演练工具的离线安全校验。

不启动 Docker、MinIO 或应用；只验证目标边界、脱敏、完整恢复预检、
对象版本清单和 ZIP 附件/控制项计数。真实 PostgreSQL+MinIO 流程由
``tools/disaster_drill.py run`` 在 /var/tmp 的证据目录中执行。
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
TOOL = ROOT / "backend" / "tools" / "disaster_drill.py"
SPEC = importlib.util.spec_from_file_location("fus_disaster_drill", TOOL)
assert SPEC is not None and SPEC.loader is not None
drill = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = drill
SPEC.loader.exec_module(drill)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_object_manifest(
    backup: Path, payload: bytes, *, storage_id: str = "课程/作业/学生/file.pdf"
) -> dict:
    blob = backup / "objects" / "blobs" / _sha(payload)
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(payload)
    manifest = {
        "format": "fus-minio-version-snapshot-v1",
        "versioning": "Enabled",
        "objectVersionCount": 1,
        "nonDeleteVersionCount": 1,
        "deleteMarkerCount": 0,
        "objects": [
            {
                "key": storage_id,
                "versionId": "version-1",
                "listSequence": 0,
                "keyVersionOrder": 0,
                "isLatest": True,
                "isDeleteMarker": False,
                "lastModified": "2026-12-14T00:00:00+00:00",
                "bytes": len(payload),
                "sha256": _sha(payload),
                "blob": f"objects/blobs/{blob.name}",
            }
        ],
    }
    (backup / "object-manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    return manifest


def _write_pg_backup(backup: Path) -> tuple[dict, bytes, bytes]:
    backup.mkdir(parents=True)
    payload = b"versioned-object"
    storage_id = "课程/作业/学生/file.pdf"
    object_manifest = _write_object_manifest(backup, payload, storage_id=storage_id)
    dump = b"database-dump"
    (backup / "database.dump").write_bytes(dump)
    snapshot = {
        "counts": {"submissions": 1},
        "submissions": [
            {
                "id": "submission-1",
                "files": [
                    {
                        "storageId": storage_id,
                        "sha256": _sha(payload),
                        "size": len(payload),
                    }
                ],
            }
        ],
    }
    snapshot_bytes = json.dumps(snapshot).encode("utf-8")
    (backup / "database-snapshot.json").write_bytes(snapshot_bytes)
    object_manifest_bytes = (backup / "object-manifest.json").read_bytes()
    total = {
        "format": "fus-postgres-minio-half-point-backup-v1",
        "database": {
            "path": "database.dump",
            "bytes": len(dump),
            "sha256": _sha(dump),
            "snapshotPath": "database-snapshot.json",
            "snapshotBytes": len(snapshot_bytes),
            "snapshotSha256": _sha(snapshot_bytes),
        },
        "objects": {
            "manifestPath": "object-manifest.json",
            "manifestBytes": len(object_manifest_bytes),
            "manifestSha256": _sha(object_manifest_bytes),
            "objectVersionCount": 1,
            "blobCount": 1,
            "blobBytes": len(payload),
            "referencedStorageIdCount": 1,
        },
    }
    (backup / "manifest.json").write_text(json.dumps(total), encoding="utf-8")
    assert object_manifest["objects"][0]["sha256"] == _sha(payload)
    return total, dump, snapshot_bytes


def _zip_payload(
    attachments: dict[str, bytes], *, missing_count: int = 0
) -> bytes:
    buffer = io.BytesIO()
    entries: list[dict] = []
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        status = b"\xef\xbb\xbfstatus\r\n"
        status_path = "作业/提交状态表.csv"
        archive.writestr(status_path, status)
        entries.append(
            {
                "path": status_path,
                "bytes": len(status),
                "sha256": _sha(status),
                "kind": "status_csv",
            }
        )
        for index, (name, payload) in enumerate(attachments.items()):
            member = f"作业/学生/{name}"
            archive.writestr(member, payload)
            entries.append(
                {
                    "path": member,
                    "bytes": len(payload),
                    "sha256": _sha(payload),
                    "originalName": name,
                    "studentId": f"s{index}",
                }
            )
        missing = json.dumps(
            {"count": missing_count, "items": [] if not missing_count else [{"file": "x"}]}
        ).encode("utf-8")
        missing_path = "作业/缺失清单.json"
        archive.writestr(missing_path, missing)
        entries.append(
            {
                "path": missing_path,
                "bytes": len(missing),
                "sha256": _sha(missing),
                "kind": "missing_manifest",
            }
        )
        manifest = json.dumps({"files": entries}).encode("utf-8")
        archive.writestr("作业/manifest.json", manifest)
    return buffer.getvalue()


def test_redact_removes_all_known_secrets() -> None:
    text = "token=abc123 password=p%2Fq endpoint http://host"
    assert drill._redact(text, {"abc123", "p/q"}) == (
        "token=<redacted> password=<redacted> endpoint http://host"
    )


def test_evidence_root_must_be_new_direct_var_tmp_child() -> None:
    parent = Path(tempfile.mkdtemp(prefix="fus-drill-test-parent.", dir="/var/tmp"))
    try:
        with pytest.raises(drill.DrillError, match="直接子目录"):
            drill.validate_evidence_root(parent / "nested")
        existing = Path(tempfile.mkdtemp(prefix="fus-drill-existing.", dir="/var/tmp"))
        try:
            with pytest.raises(drill.DrillError, match="拒绝覆盖"):
                drill.validate_evidence_root(existing)
        finally:
            shutil.rmtree(existing, ignore_errors=True)
    finally:
        shutil.rmtree(parent, ignore_errors=True)


def test_object_manifest_round_trip(tmp_path: Path) -> None:
    backup = tmp_path / "backup"
    backup.mkdir()
    _write_object_manifest(backup, b"versioned-object")
    result = drill.Drill._verify_object_backup(backup)
    assert result["verified"] is True
    assert result["blobCount"] == 1
    assert result["latestStates"]["课程/作业/学生/file.pdf"]["isDeleteMarker"] is False


@pytest.mark.parametrize("mode", ["corrupt", "missing"])
def test_object_manifest_rejects_tamper_and_missing(tmp_path: Path, mode: str) -> None:
    backup = tmp_path / "backup"
    backup.mkdir()
    _write_object_manifest(backup, b"versioned-object")
    blob = next((backup / "objects" / "blobs").iterdir())
    if mode == "corrupt":
        blob.write_bytes(b"tampered")
        match = "实际字节数不一致"
    else:
        blob.unlink()
        match = "缺件"
    with pytest.raises(drill.BackupIntegrityError, match=match):
        drill.Drill._verify_object_backup(backup)


def test_unified_preflight_checks_dump_snapshot_manifest_blob_and_references(
    tmp_path: Path,
) -> None:
    backup = tmp_path / "backup"
    _write_pg_backup(backup)
    result = drill.Drill._preflight_pg_restore(backup)
    assert result["verified"] is True
    assert result["referencedObjectCount"] == 1
    assert result["objects"]["blobCount"] == 1

    (backup / "database.dump").write_bytes(b"database-dump-tampered")
    with pytest.raises(drill.BackupIntegrityError, match="database.dump实际字节数不一致"):
        drill.Drill._preflight_pg_restore(backup)


def test_unified_preflight_rejects_snapshot_reference_digest_mismatch(
    tmp_path: Path,
) -> None:
    backup = tmp_path / "backup"
    total, _dump, snapshot = _write_pg_backup(backup)
    changed = json.loads(snapshot)
    changed["submissions"][0]["files"][0]["sha256"] = "0" * 64
    changed_bytes = json.dumps(changed).encode("utf-8")
    (backup / "database-snapshot.json").write_bytes(changed_bytes)
    total["database"]["snapshotBytes"] = len(changed_bytes)
    total["database"]["snapshotSha256"] = _sha(changed_bytes)
    (backup / "manifest.json").write_text(json.dumps(total), encoding="utf-8")
    with pytest.raises(drill.BackupIntegrityError, match="数据库引用摘要/字节数与对象不一致"):
        drill.Drill._preflight_pg_restore(backup)


def test_zip_counts_only_attachments_and_rejects_missing_control(tmp_path: Path) -> None:
    attachments = {"a.pdf": b"alpha", "b.pdf": b"beta"}
    payload = _zip_payload(attachments)
    result = drill.Drill._inspect_export_zip(
        payload, {name: _sha(data) for name, data in attachments.items()}
    )
    assert result["attachmentCount"] == 2
    assert result["expectedAttachmentCount"] == 2
    assert result["controlFileCount"] == 2
    assert result["missingCount"] == 0

    one = _zip_payload({"a.pdf": b"alpha"})
    one_result = drill.Drill._inspect_export_zip(one, {"a.pdf": _sha(b"alpha")})
    assert one_result["attachmentCount"] == 1

    missing = _zip_payload(attachments, missing_count=1)
    with pytest.raises(drill.DrillError, match="导出存在缺件"):
        drill.Drill._inspect_export_zip(
            missing, {name: _sha(data) for name, data in attachments.items()}
        )
