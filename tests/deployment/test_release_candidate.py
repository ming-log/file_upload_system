"""Safety and offline-integrity tests for the release candidate tooling."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import ModuleType


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "ops" / "release" / "candidate.py"
TAGS = {
    "backend": "homework-upload-system-backend:candidate-test",
    "frontend": "homework-upload-system-frontend:candidate-test",
}


def load_candidate_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("release_candidate_tested", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_fake_docker_save(
    path: Path,
    *,
    candidate_version: str,
    base_commit: str,
    source_digest: str,
    extra_member: str | None = None,
    oci: bool = False,
) -> list[dict]:
    records = []
    entries = []
    contents: dict[str, bytes] = {}
    oci_manifests = []
    for role in ("backend", "frontend"):
        layer = f"{role}-layer".encode()
        layer_name = "blobs/sha256/" + digest(layer)
        config = {
            "architecture": "amd64",
            "os": "linux",
            "config": {
                "Labels": {
                    "com.file-upload-system.candidate.version": candidate_version,
                    "org.opencontainers.image.revision": base_commit,
                    "com.file-upload-system.candidate.source-sha256": source_digest,
                }
            },
            "rootfs": {"type": "layers", "diff_ids": ["sha256:" + digest(layer)]},
        }
        config_bytes = json.dumps(config, separators=(",", ":")).encode()
        config_name = "blobs/sha256/" + digest(config_bytes)
        contents[layer_name] = layer
        contents[config_name] = config_bytes
        entries.append(
            {"Config": config_name, "RepoTags": [TAGS[role]], "Layers": [layer_name]}
        )
        records.append(
            {
                "role": role,
                "tag": TAGS[role],
                "image_id": "sha256:" + digest(config_bytes),
                "config_digest": "sha256:" + digest(config_bytes),
                "architecture": "amd64",
                "os": "linux",
            }
        )
        if oci:
            image_manifest = {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "config": {
                    "mediaType": "application/vnd.oci.image.config.v1+json",
                    "digest": "sha256:" + digest(config_bytes),
                    "size": len(config_bytes),
                },
                "layers": [
                    {
                        "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                        "digest": "sha256:" + digest(layer),
                        "size": len(layer),
                    }
                ],
            }
            manifest_bytes = json.dumps(image_manifest, separators=(",", ":")).encode()
            manifest_name = "blobs/sha256/" + digest(manifest_bytes)
            contents[manifest_name] = manifest_bytes
            child_index = {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": [
                    {
                        "mediaType": "application/vnd.oci.image.manifest.v1+json",
                        "digest": "sha256:" + digest(manifest_bytes),
                        "size": len(manifest_bytes),
                        "platform": {"architecture": "amd64", "os": "linux"},
                    }
                ],
            }
            child_bytes = json.dumps(child_index, separators=(",", ":")).encode()
            child_name = "blobs/sha256/" + digest(child_bytes)
            contents[child_name] = child_bytes
            records[-1]["image_id"] = "sha256:" + digest(child_bytes)
            oci_manifests.append(
                {
                    "mediaType": "application/vnd.oci.image.index.v1+json",
                    "digest": "sha256:" + digest(child_bytes),
                    "size": len(child_bytes),
                    "annotations": {
                        "io.containerd.image.name": "docker.io/library/" + TAGS[role],
                        "org.opencontainers.image.ref.name": TAGS[role].rsplit(":", 1)[1],
                    },
                }
            )
    contents["manifest.json"] = json.dumps(entries).encode()
    if oci:
        contents["oci-layout"] = json.dumps({"imageLayoutVersion": "1.0.0"}).encode()
        contents["index.json"] = json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": oci_manifests,
            },
            separators=(",", ":"),
        ).encode()
    if extra_member:
        contents[extra_member] = b"escape"

    with tarfile.open(path, "w:gz") as archive:
        for name, data in contents.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o600
            archive.addfile(info, io.BytesIO(data))
    return records


def write_bundle(
    root: Path,
    *,
    candidate_version: str = "20260101t000000z-test",
    extra_archive_member: str | None = None,
    omit_overlay: bool = False,
    oci: bool = False,
) -> tuple[Path, ModuleType]:
    module = load_candidate_module()
    bundle = root / "bundle"
    bundle.mkdir(mode=0o700)
    base_commit = "a" * 40
    backend_context = [
        {"path": "Dockerfile", "size": 1, "sha256": "1" * 64},
        {"path": "app/main.py", "size": 1, "sha256": "2" * 64},
    ]
    frontend_context = [
        {"path": "Dockerfile", "size": 1, "sha256": "3" * 64},
        {"path": "src/main.tsx", "size": 1, "sha256": "4" * 64},
    ]
    contexts = {
        "backend": {
            "files": backend_context,
            "tree_sha256": module.tree_digest(backend_context, prefix="backend/"),
        },
        "frontend": {
            "files": frontend_context,
            "tree_sha256": module.tree_digest(frontend_context, prefix="frontend/"),
        },
    }
    combined = hashlib.sha256()
    for name in ("backend", "frontend"):
        combined.update(f"{name}\t{contexts[name]['tree_sha256']}\n".encode())
    source_digest = combined.hexdigest()
    archive = bundle / module.ARCHIVE_NAME
    images = build_fake_docker_save(
        archive,
        candidate_version=candidate_version,
        base_commit=base_commit,
        source_digest=source_digest,
        extra_member=extra_archive_member,
        oci=oci,
    )

    names = [module.ARCHIVE_NAME, module.VERIFY_SCRIPT_NAME]
    (bundle / module.VERIFY_SCRIPT_NAME).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    if not omit_overlay:
        names.extend((module.COMMON_OVERLAY_NAME, module.MULTI_OVERLAY_NAME))
        (bundle / module.COMMON_OVERLAY_NAME).write_text(
            module.common_overlay(TAGS["backend"], TAGS["frontend"]), encoding="utf-8"
        )
        (bundle / module.MULTI_OVERLAY_NAME).write_text(
            module.multi_overlay(TAGS["backend"]), encoding="utf-8"
        )
    files = module.package_file_metadata(bundle, names)
    manifest = {
        "schema_version": module.SCHEMA_VERSION,
        "candidate_version": candidate_version,
        "built_at": "2026-01-01T00:00:00Z",
        "base_commit": base_commit,
        "source_tree_sha256": source_digest,
        "contexts": contexts,
        "images": images,
        "files": files,
        "archive": {
            "path": module.ARCHIVE_NAME,
            "sha256": files[module.ARCHIVE_NAME]["sha256"],
            "size_bytes": files[module.ARCHIVE_NAME]["size"],
        },
    }
    (bundle / module.MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    module.write_checksums(bundle, names)
    return bundle, module


class ReleaseCandidateTests(unittest.TestCase):
    def test_allowlisted_context_excludes_dotenv_data_cache_and_keys(self) -> None:
        module = load_candidate_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            app = repo / "backend" / "app"
            app.mkdir(parents=True)
            (app / "main.py").write_text("print('ok')\n", encoding="utf-8")
            (app / ".env").write_text("SECRET=value\n", encoding="utf-8")
            (app / "server.key").write_text("secret\n", encoding="utf-8")
            (app / "__pycache__").mkdir()
            (app / "__pycache__" / "main.pyc").write_bytes(b"cache")
            (repo / "backend" / ".dockerignore").write_text("**/.env\n", encoding="utf-8")
            (repo / "backend" / "README.md").write_text("readme\n", encoding="utf-8")
            (repo / "backend" / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
            (repo / ".env.prod.example").write_text("EXAMPLE=1\n", encoding="utf-8")

            copied = module.copy_allowlisted_context(
                repo,
                root / "context",
                (".dockerignore", "Dockerfile", "README.md", "app"),
                source_prefix="backend",
            )
            self.assertEqual(
                [item.path for item in copied], [".dockerignore", "Dockerfile", "README.md", "app/main.py"]
            )
            self.assertFalse((root / "context" / ".env").exists())
            self.assertFalse((root / "context" / ".env.prod.example").exists())

    def test_offline_verification_accepts_well_formed_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle, module = write_bundle(Path(tmp))
            result = module.verify_bundle(bundle)
            self.assertEqual(result["status"], "passed")
            self.assertEqual({item["tag"] for item in result["images"]}, set(TAGS.values()))
            self.assertEqual(result["mode"], "offline-no-docker-no-network")

    def test_offline_verification_rejects_tamper_and_missing_member(self) -> None:
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            bundle, module = write_bundle(Path(first))
            archive = bundle / module.ARCHIVE_NAME
            archive.write_bytes(archive.read_bytes() + b"tamper")
            with self.assertRaisesRegex(module.CandidateError, "hash/size mismatch"):
                module.verify_bundle(bundle)

            bundle2, module2 = write_bundle(Path(second))
            (bundle2 / module2.COMMON_OVERLAY_NAME).unlink()
            with self.assertRaisesRegex(module2.CandidateError, "membership mismatch"):
                module2.verify_bundle(bundle2)

    def test_offline_verification_accepts_docker29_oci_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle, module = write_bundle(Path(tmp), oci=True)
            result = module.verify_bundle(bundle)
            self.assertEqual(result["status"], "passed")
            self.assertIsNotNone(result["images"][0]["image_id"])
            self.assertEqual(
                {item["tag"] for item in result["images"]}, set(TAGS.values())
            )

    def test_compose_check_is_quiet_same_project_and_volume_aware(self) -> None:
        module = load_candidate_module()
        work = Path(tempfile.mkdtemp(prefix="release-compose-test-", dir="/var/tmp"))
        try:
            backend = "homework-upload-system-backend:candidate-test"
            frontend = "homework-upload-system-frontend:candidate-test"
            common = work / module.COMMON_OVERLAY_NAME
            multi = work / module.MULTI_OVERLAY_NAME
            common.write_text(module.common_overlay(backend, frontend), encoding="utf-8")
            multi.write_text(module.multi_overlay(backend), encoding="utf-8")
            result = module.validate_compose_overlays(
                REPO_ROOT,
                work,
                backend,
                frontend,
                common,
                multi,
                project_name="candidate-volume-test",
            )
            self.assertTrue(result["quiet_config_check"])
            self.assertTrue(result["same_project_for_both_modes"])
            self.assertEqual(result["project_name"], "candidate-volume-test")
            volumes = result["persistent_volumes"]
            self.assertEqual(
                volumes["prod_bind"]["source"],
                str((REPO_ROOT / "data" / "backend").resolve()),
            )
            self.assertEqual(
                volumes["multi_named"],
                {
                    "postgres_data": "candidate-volume-test_postgres_data",
                    "uploaded_files": "candidate-volume-test_uploaded_files",
                    "shared_tmp": "candidate-volume-test_shared_tmp",
                },
            )
        finally:
            import shutil

            shutil.rmtree(work, ignore_errors=True)

    def test_repackage_preserves_evidence_and_uses_safe_shell_examples(self) -> None:
        module = load_candidate_module()
        root = Path(tempfile.mkdtemp(prefix="release-repackage-test-", dir="/var/tmp"))
        try:
            source_root = root / "source-root"
            source_root.mkdir(mode=0o700)
            source, _ = write_bundle(source_root)
            source_manifest = json.loads((source / module.MANIFEST_NAME).read_text(encoding="utf-8"))
            source_archive = (source / module.ARCHIVE_NAME).read_bytes()
            source_digest = module._directory_digest(source)
            output = root / "candidate"
            result = module.repackage_bundle(source, output, REPO_ROOT)
            self.assertEqual(result["status"], "repackaged-and-verified")
            self.assertTrue(result["source_unchanged"])
            self.assertEqual(module._directory_digest(source), source_digest)
            self.assertEqual((output / module.ARCHIVE_NAME).read_bytes(), source_archive)
            output_manifest = json.loads((output / module.MANIFEST_NAME).read_text(encoding="utf-8"))
            self.assertEqual(output_manifest["candidate_version"], source_manifest["candidate_version"])
            self.assertEqual(output_manifest["built_at"], source_manifest["built_at"])
            self.assertEqual(output_manifest["images"], source_manifest["images"])
            self.assertEqual(output_manifest["archive"], source_manifest["archive"])
            readme = (output / module.PACKAGE_README_NAME).read_text(encoding="utf-8")
            candidate_doc = (output / "candidate.md").read_text(encoding="utf-8")
            self.assertNotRegex(readme, r"<[^>\n]+>")
            self.assertNotIn("<交付目录名>", candidate_doc)
            self.assertNotIn("<本目录>", candidate_doc)
            for required in ("config --quiet", "--env-file", "--no-build", "--pull never", "COMPOSE_PROJECT_NAME"):
                self.assertIn(required, readme)
            self.assertIn(r"printf 'AUTH_SECRET_KEY=%s\n'", readme)
        finally:
            import shutil

            shutil.rmtree(root, ignore_errors=True)

    def test_deliver_nests_candidate_and_keeps_outer_files_out_of_inner_manifest(self) -> None:
        module = load_candidate_module()
        root = Path(tempfile.mkdtemp(prefix="release-delivery-test-", dir="/var/tmp"))
        try:
            source_root = root / "source-root"
            source_root.mkdir(mode=0o700)
            source, _ = write_bundle(source_root)
            output = root / "delivery"
            result = module.deliver(source, output, REPO_ROOT)
            self.assertEqual(result["status"], "delivered-and-verified")
            self.assertEqual(result["outer_verification"]["status"], "passed")
            self.assertEqual(result["clean_unpack_candidate_verification"]["status"], "passed")
            self.assertEqual(result["clean_unpack_compose_verification"]["status"], "passed")
            candidate = output / "candidate"
            inner_manifest = json.loads((candidate / module.MANIFEST_NAME).read_text(encoding="utf-8"))
            self.assertEqual(set(inner_manifest["files"]), set(module.PACKAGE_FILE_NAMES))
            self.assertNotIn(module.CHECKSUMS_NAME, inner_manifest["files"])
            self.assertFalse((candidate / f"{output.name}.tar.gz").exists())
            decision = json.loads((output / "decision.pending.json").read_text(encoding="utf-8"))
            self.assertEqual(decision["status"], "pending")
            self.assertEqual(decision["candidate"]["mode"], "pending")
            self.assertEqual(decision["candidate"]["reference"], "20260101t000000z-test")
            self.assertTrue(Path(result["archive"]["path"]).is_file())
        finally:
            import shutil

            shutil.rmtree(root, ignore_errors=True)

    def test_decision_pending_prefills_candidate_and_keeps_release_items_pending(self) -> None:
        module = load_candidate_module()
        with tempfile.TemporaryDirectory() as tmp:
            bundle, _ = write_bundle(Path(tmp))
            manifest = json.loads((bundle / module.MANIFEST_NAME).read_text(encoding="utf-8"))
            decision = module.decision_pending(manifest)
            self.assertEqual(decision["candidate"]["reference"], manifest["candidate_version"])
            self.assertEqual(
                decision["candidate"]["backendArtifactDigest"],
                module._manifest_image(manifest, "backend")["image_id"],
            )
            self.assertEqual(decision["status"], "pending")
            self.assertEqual(decision["candidate"]["mode"], "pending")
            self.assertEqual(decision["rollback"]["decision"], "pending")
            self.assertEqual(decision["finalDecision"], "pending")

    def test_offline_verification_rejects_archive_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle, module = write_bundle(Path(tmp), extra_archive_member="../escape")
            with self.assertRaisesRegex(module.CandidateError, "path traversal"):
                module.verify_bundle(bundle)


if __name__ == "__main__":
    unittest.main()
