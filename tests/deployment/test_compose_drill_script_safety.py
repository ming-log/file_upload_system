"""Safety contract tests for the end-to-end Compose drill launcher."""

from __future__ import annotations

import os
import shlex
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("compose_drill.sh")


class ComposeDrillScriptSafetyTests(unittest.TestCase):
    @staticmethod
    def _finalizer_functions() -> str:
        text = SCRIPT.read_text(encoding="utf-8")
        begin = "# BEGIN FINALIZER_FUNCTIONS\n"
        end = "# END FINALIZER_FUNCTIONS\n"
        start = text.index(begin)
        finish = text.index(end, start)
        return text[start:finish]

    def _run_finalizer(
        self,
        *,
        cleanup_status: int = 0,
        privacy_status: int = 0,
        private_status: int = 0,
        sha_stub: str | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], Path]:
        root_context = tempfile.TemporaryDirectory(prefix="drill-finalizer-")
        self.addCleanup(root_context.cleanup)
        root = Path(root_context.name)
        evidence = root / "evidence"
        evidence.mkdir()
        (evidence / "RESULTS.md").write_text("synthetic result\n", encoding="utf-8")
        (evidence / "DRILL_COMPLETE").write_text("stale marker\n", encoding="utf-8")
        bin_dir = root / "bin"
        bin_dir.mkdir()
        if sha_stub is not None:
            sha = bin_dir / "sha256sum"
            sha.write_text(sha_stub, encoding="utf-8")
            sha.chmod(0o755)

        harness = root / "harness.sh"
        harness.write_text(
            textwrap.dedent(
                f"""
                #!/usr/bin/env bash
                set -euo pipefail
                ROOT={shlex.quote(str(root))}
                EVIDENCE={shlex.quote(str(evidence))}
                ENV_FILE={shlex.quote(str(root / 'secrets' / 'drill.env'))}
                RESTORE_ENV={shlex.quote(str(root / 'secrets' / 'restore.env'))}
                PROJECT=fusdrill-finalizer-test
                RESTORE_PROJECT=fusdrillrestore-finalizer-test
                BACKEND_IMAGE=homework-upload-system-backend:finalizer-test
                FRONTEND_IMAGE=homework-upload-system-frontend:finalizer-test
                PRIMARY_RESOURCES_OWNED=0
                RESTORE_RESOURCES_OWNED=0
                IMAGES_OWNED=0
                primary() {{ return 99; }}
                restore() {{ return 99; }}
                docker_safe() {{ return 99; }}
                {self._finalizer_functions()}
                cleanup_resources() {{ return {cleanup_status}; }}
                redact_evidence() {{ return {privacy_status}; }}
                remove_private_material() {{ return {private_status}; }}
                true
                finalize
                """
            ),
            encoding="utf-8",
        )
        env = {
            "PATH": f"{bin_dir}:{os.environ.get('PATH', os.defpath)}",
            "HOME": str(root),
        }
        result = subprocess.run(
            ["bash", str(harness)],
            cwd=SCRIPT.parents[2],
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        return result, evidence

    def test_existing_paths_and_symlinks_are_rejected_without_mutation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="drill-existing-") as tmp:
            root = Path(tmp)
            existing = root / "existing"
            existing.mkdir(mode=0o755)
            sentinel = existing / "keep.txt"
            sentinel.write_text("keep\n", encoding="utf-8")
            before_mode = existing.stat().st_mode & 0o777
            for argument in (existing, root / "link"):
                if argument.name == "link":
                    argument.symlink_to(existing, target_is_directory=True)
                result = subprocess.run(
                    ["bash", str(SCRIPT), str(argument)],
                    cwd=SCRIPT.parents[2],
                    env={"PATH": os.environ.get("PATH", os.defpath)},
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                )
                self.assertEqual(result.returncode, 64, result.stderr)
                self.assertIn("refusing positional paths", result.stderr)
            self.assertEqual(existing.stat().st_mode & 0o777, before_mode)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep\n")
            self.assertFalse((root / "evidence").exists())
            self.assertFalse((root / "secrets").exists())

    def test_launcher_uses_atomic_private_root_explicit_project_and_minimal_env(self) -> None:
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("ROOT=$(mktemp -d /var/tmp/file-upload-compose-drill.XXXXXX)", text)
        self.assertIn("[[ -d \"$ROOT\" && ! -L \"$ROOT\" && -O \"$ROOT\" ]]", text)
        self.assertNotIn("file-upload-compose-drill.latest", text)
        self.assertIn("env -i", text)
        self.assertIn("COMPOSE_DISABLE_ENV_FILE=1", text)
        self.assertIn("DOCKER_HOST=unix:///var/run/docker.sock", text)
        self.assertIn("docker_safe compose -p \"$PROJECT\"", text)
        self.assertIn("docker_safe compose -p \"$RESTORE_PROJECT\"", text)
        self.assertIn("assert_project_absent \"$PROJECT\"", text)
        self.assertIn("assert_images_absent", text)
        self.assertIn("trap cleanup_preflight EXIT", text)
        self.assertLess(text.index("trap cleanup_preflight EXIT"), text.index("assert_images_absent"))
        self.assertLess(text.index("assert_images_absent"), text.index("trap finalize EXIT"))
        self.assertIn("compose-drill-script.sha256", text)
        self.assertIn('"hostTargetedBackendTests": "see targeted-backend-tests.log"', text)
        self.assertIn("ports: !override", SCRIPT.with_name("compose_drill.mail.yml").read_text())
        self.assertNotIn("127.0.0.1:${FRONTEND_PORT", (SCRIPT.parents[2] / "docker-compose.multi.yml").read_text())

    def test_preflight_image_collision_never_calls_destructive_docker_cleanup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="drill-preflight-stub-") as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            calls = root / "docker-calls.log"
            docker = bin_dir / "docker"
            docker.write_text(
                "#!/usr/bin/env bash\n"
                f"printf '%s\\n' \"$*\" >> {shlex.quote(str(calls))}\n"
                "case \"$*\" in\n"
                "  ps\\ -aq*|volume\\ ls\\ -q*|network\\ ls\\ -q*) exit 0 ;;\n"
                "  image\\ inspect\\ *frontend*) exit 0 ;;\n"
                "  image\\ inspect\\ *) exit 1 ;;\n"
                "  *down*|image\\ rm*) exit 98 ;;\n"
                "  *) exit 0 ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            docker.chmod(0o755)
            before_roots = set(Path("/var/tmp").glob("file-upload-compose-drill.*"))
            result = subprocess.run(
                ["bash", str(SCRIPT)],
                cwd=SCRIPT.parents[2],
                env={"PATH": f"{bin_dir}:{os.environ.get('PATH', os.defpath)}"},
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            after_roots = set(Path("/var/tmp").glob("file-upload-compose-drill.*"))
            logged = calls.read_text(encoding="utf-8")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("image tag collision detected", result.stderr)
            self.assertIn("image inspect", logged)
            self.assertNotIn("image rm", logged)
            self.assertNotIn(" down ", f" {logged} ")
            self.assertEqual(after_roots, before_roots)

    def test_finalizer_success_writes_marker_only_after_verified_manifest(self) -> None:
        result, evidence = self._run_finalizer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("DRILL_COMPLETE", result.stdout)
        self.assertTrue((evidence / "DRILL_COMPLETE").is_file())
        manifest = (evidence / "SHA256SUMS.evidence").read_text(encoding="utf-8")
        self.assertIn("./RESULTS.md", manifest)
        self.assertNotIn("DRILL_COMPLETE", manifest)

    def test_manifest_generation_failure_removes_stale_marker_and_exits_nonzero(self) -> None:
        result, evidence = self._run_finalizer(sha_stub="#!/bin/sh\nexit 1\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("checksum=1", result.stderr)
        self.assertNotIn("DRILL_COMPLETE", result.stdout)
        self.assertFalse((evidence / "DRILL_COMPLETE").exists())

    def test_manifest_verification_failure_never_writes_success_marker(self) -> None:
        result, evidence = self._run_finalizer(
            sha_stub=(
                "#!/bin/sh\n"
                "if [ \"${1:-}\" = \"-c\" ]; then exit 1; fi\n"
                "exec /usr/bin/sha256sum \"$@\"\n"
            )
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("checksum=1", result.stderr)
        self.assertNotIn("DRILL_COMPLETE", result.stdout)
        self.assertFalse((evidence / "DRILL_COMPLETE").exists())

    def test_cleanup_privacy_and_private_failures_block_success_marker(self) -> None:
        cases = (
            ({"cleanup_status": 7}, "cleanup=7"),
            ({"privacy_status": 9}, "privacy=9"),
            ({"private_status": 8}, "private=8"),
        )
        for kwargs, expected in cases:
            with self.subTest(expected=expected):
                result, evidence = self._run_finalizer(**kwargs)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)
                self.assertNotIn("DRILL_COMPLETE", result.stdout)
                self.assertFalse((evidence / "DRILL_COMPLETE").exists())

    def test_cleanup_requires_exact_owned_images_to_be_absent(self) -> None:
        with tempfile.TemporaryDirectory(prefix="drill-cleanup-stub-") as tmp:
            root = Path(tmp)
            evidence = root / "evidence"
            evidence.mkdir()
            calls = root / "docker-calls.log"
            backend = "homework-upload-system-backend:cleanup-test"
            frontend = "homework-upload-system-frontend:cleanup-test"
            harness = root / "cleanup-harness.sh"
            harness.write_text(
                textwrap.dedent(
                    f"""
                    #!/usr/bin/env bash
                    set -euo pipefail
                    ROOT={shlex.quote(str(root))}
                    EVIDENCE={shlex.quote(str(evidence))}
                    ENV_FILE={shlex.quote(str(root / 'primary.env'))}
                    RESTORE_ENV={shlex.quote(str(root / 'restore.env'))}
                    PROJECT=fusdrill-cleanup-test
                    RESTORE_PROJECT=fusdrillrestore-cleanup-test
                    BACKEND_IMAGE={shlex.quote(backend)}
                    FRONTEND_IMAGE={shlex.quote(frontend)}
                    PRIMARY_RESOURCES_OWNED=0
                    RESTORE_RESOURCES_OWNED=0
                    IMAGES_OWNED=1
                    primary() {{ return 99; }}
                    restore() {{ return 99; }}
                    docker_safe() {{
                      printf '%s\\n' "$*" >> {shlex.quote(str(calls))}
                      case "$*" in
                        "image inspect {backend}") return 0 ;;
                        "image inspect {frontend}") return 1 ;;
                        "image rm"*) return 0 ;;
                        ps\\ *) return 0 ;;
                        volume\\ *) return 0 ;;
                        network\\ *) return 0 ;;
                        *) return 77 ;;
                      esac
                    }}
                    {self._finalizer_functions()}
                    cleanup_resources
                    """
                ),
                encoding="utf-8",
            )
            result = subprocess.run(
                ["bash", str(harness)],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            verification = (evidence / "cleanup-verification.txt").read_text(encoding="utf-8")
            self.assertIn("image_backend_present=1", verification)
            self.assertIn(f"image rm {backend}", calls.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
