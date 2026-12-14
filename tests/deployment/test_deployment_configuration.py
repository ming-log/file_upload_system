"""Static deployment checks using only synthetic environment values.

The suite never reads ``.env``/``.env.prod`` and never starts containers.  It runs
``docker compose config`` from a temporary working directory with an explicit
synthetic env file so the repository's user configuration is not consulted.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
AUTH_SECRET = "compose-config-only-secret-0123456789abcdef"
DB_PASSWORD = "compose-config-only-db-password"
ADMIN_PASSWORD = "compose-config-only-admin-password"
DATABASE_URL = (
    "postgresql+psycopg://homework:compose-config-only-db-password@postgres:5432/homework"
)


class ComposeConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.docker = shutil.which("docker")
        if cls.docker is None:
            raise unittest.SkipTest("docker compose is not installed")

    def _environment(self, **overrides: str) -> dict[str, str]:
        values = {
            "AUTH_SECRET_KEY": AUTH_SECRET,
            "AUTH_LEGACY_JWT_COMPAT": "false",
            "ADMIN_ACCOUNT": "admin",
            "ADMIN_PASSWORD": ADMIN_PASSWORD,
            "ADMIN_EMAIL": "admin@example.invalid",
            "ADMIN_NAME": "Compose Test Admin",
            "CORS_ORIGINS": "https://example.invalid",
            "DATABASE_URL": DATABASE_URL,
            "POSTGRES_DB": "homework",
            "POSTGRES_USER": "homework",
            "POSTGRES_PASSWORD": DB_PASSWORD,
            "FRONTEND_PORT": "18880",
        }
        values.update(overrides)
        return values

    def _config(
        self,
        filename: str,
        *,
        values: dict[str, str] | None = None,
        profiles: tuple[str, ...] = (),
        additional_files: tuple[str, ...] = (),
        expect_success: bool = True,
    ) -> dict:
        values = values if values is not None else self._environment()
        with tempfile.TemporaryDirectory(prefix="file-upload-compose-test-") as tmp:
            temp = Path(tmp)
            env_file = temp / "synthetic.env"
            env_file.write_text(
                "".join(f"{key}={value}\n" for key, value in values.items()),
                encoding="utf-8",
            )
            command = [self.docker, "compose"]
            for compose_file in (filename, *additional_files):
                command.extend(("-f", str(REPO_ROOT / compose_file)))
            command.extend(("--env-file", str(env_file)))
            for profile in profiles:
                command.extend(("--profile", profile))
            command.extend(("config", "--no-env-resolution", "--format", "json"))
            # Keep only process plumbing; no inherited deployment credentials.
            process_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": os.environ.get("HOME", str(temp)),
                "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", str(temp)),
                "DOCKER_CONFIG": os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker")),
                "COMPOSE_DISABLE_ENV_FILE": "1",
            }
            result = subprocess.run(
                command,
                cwd=temp,
                env=process_env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            if expect_success:
                self.assertEqual(result.returncode, 0, result.stderr)
                return json.loads(result.stdout)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            return {"stderr": result.stderr, "stdout": result.stdout}

    def test_multi_instance_requires_real_secrets(self) -> None:
        missing_auth = self._environment()
        missing_auth.pop("AUTH_SECRET_KEY")
        result = self._config(
            "docker-compose.multi.yml",
            values=missing_auth,
            profiles=("bootstrap", "migrate", "ops"),
            expect_success=False,
        )
        self.assertIn("AUTH_SECRET_KEY", result["stderr"])

        missing_postgres = self._environment()
        missing_postgres.pop("POSTGRES_PASSWORD")
        result = self._config(
            "docker-compose.multi.yml",
            values=missing_postgres,
            profiles=("bootstrap", "migrate", "ops"),
            expect_success=False,
        )
        self.assertIn("POSTGRES_PASSWORD", result["stderr"])

        prod_missing_auth = self._environment()
        prod_missing_auth.pop("AUTH_SECRET_KEY")
        result = self._config(
            "docker-compose.prod.yml",
            values=prod_missing_auth,
            expect_success=False,
        )
        self.assertIn("AUTH_SECRET_KEY", result["stderr"])

    def test_multi_instance_shared_runtime_contract(self) -> None:
        default_config = self._config("docker-compose.multi.yml")
        self.assertEqual(
            set(default_config["services"]),
            {"postgres", "backend", "export-worker", "frontend"},
        )
        self.assertNotIn("init", default_config["services"])
        self.assertNotIn("migrate", default_config["services"])

        config = self._config(
            "docker-compose.multi.yml",
            profiles=("bootstrap", "migrate", "ops"),
        )
        services = config["services"]
        self.assertTrue(
            {"postgres", "init", "migrate", "backend", "export-worker", "frontend", "ops"}
            <= set(services)
        )

        backend = services["backend"]
        worker = services["export-worker"]
        self.assertGreaterEqual(int(backend["deploy"]["replicas"]), 2)
        self.assertEqual(backend["environment"]["APP_ENV"], "production")
        self.assertEqual(backend["environment"]["AUTH_SECRET_KEY"], AUTH_SECRET)
        self.assertEqual(worker["environment"]["AUTH_SECRET_KEY"], AUTH_SECRET)
        self.assertEqual(backend["environment"]["DATABASE_URL"], DATABASE_URL)
        self.assertEqual(worker["environment"]["DATABASE_URL"], DATABASE_URL)
        self.assertEqual(backend["environment"]["EXPORT_JOB_INLINE_WORKER"], "false")
        self.assertEqual(set(backend["depends_on"]), {"postgres"})

        backend_sources = {volume["source"] for volume in backend.get("volumes", [])}
        worker_sources = {volume["source"] for volume in worker.get("volumes", [])}
        self.assertTrue({"uploaded_files", "shared_tmp"} <= backend_sources)
        self.assertTrue({"uploaded_files", "shared_tmp"} <= worker_sources)

        self.assertIn("app.export_worker", worker["command"])
        init_command = "\n".join(services["init"]["command"])
        migrate_command = "\n".join(services["migrate"]["command"])
        self.assertIn("app.create_admin", init_command)
        self.assertIn("app.migrate_database", migrate_command)
        self.assertIn("pg_isready", services["postgres"]["healthcheck"]["test"][1])
        self.assertNotIn("ports", services["postgres"])
        self.assertNotIn("ports", backend)

    def test_multi_instance_images_and_publish_are_project_safe(self) -> None:
        values = self._environment(
            BACKEND_IMAGE="example.invalid/drill/backend:compose-test",
            FRONTEND_IMAGE="example.invalid/drill/frontend:compose-test",
        )
        config = self._config(
            "docker-compose.multi.yml",
            values=values,
            profiles=("bootstrap", "migrate", "ops"),
        )
        services = config["services"]
        for name in ("backend", "init", "migrate", "export-worker", "ops"):
            self.assertEqual(
                services[name]["image"], "example.invalid/drill/backend:compose-test"
            )
        self.assertEqual(
            services["frontend"]["image"],
            "example.invalid/drill/frontend:compose-test",
        )

        published = services["frontend"]["ports"]
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0]["target"], 80)
        self.assertEqual(published[0]["published"], "18880")
        self.assertNotEqual(published[0].get("host_ip"), "127.0.0.1")

    def test_drill_overlay_pins_loopback_and_exercises_both_smtp_modes(self) -> None:
        values = self._environment(
            BACKEND_IMAGE="example.invalid/drill/backend:overlay-test",
            FRONTEND_IMAGE="example.invalid/drill/frontend:overlay-test",
            FRONTEND_PORT="18880",
            DRILL_POSTGRES_PORT="18881",
            DRILL_SMTP_USERNAME="synthetic-smtp-user",
            DRILL_SMTP_PASSWORD="synthetic-smtp-password",
            DRILL_SMTP_SCRIPT="/tmp/smtp_capture.py",
            DRILL_API_SCRIPT="/tmp/compose_drill_api.py",
            DRILL_CERT_DIR="/tmp/drill-certs",
            DRILL_STATE_DIR="/tmp/drill-state",
            DRILL_STUDENT_PASSWORD="synthetic-student-password",
            DRILL_STUDENT_NEW_PASSWORD="synthetic-new-password",
        )
        services = self._config(
            "docker-compose.multi.yml",
            values=values,
            profiles=("bootstrap", "migrate", "ops", "drill"),
            additional_files=("tests/deployment/compose_drill.mail.yml",),
        )["services"]

        self.assertEqual(services["frontend"]["ports"][0]["host_ip"], "127.0.0.1")
        self.assertEqual(services["frontend"]["ports"][0]["published"], "18880")
        self.assertEqual(services["postgres"]["ports"][0]["host_ip"], "127.0.0.1")
        self.assertEqual(services["postgres"]["ports"][0]["published"], "18881")
        self.assertEqual(services["backend"]["environment"]["SMTP_HOST"], "smtp-capture-auth")
        self.assertEqual(
            services["backend"]["environment"]["SMTP_USERNAME"], "synthetic-smtp-user"
        )
        self.assertEqual(
            services["backend"]["environment"]["SMTP_PASSWORD"], "synthetic-smtp-password"
        )
        self.assertEqual(services["smtp-capture-auth"]["command"][-1], "required")
        self.assertEqual(services["smtp-capture-noauth"]["command"][-1], "none")
        self.assertNotIn("ports", services["smtp-capture-auth"])
        self.assertNotIn("ports", services["smtp-capture-noauth"])

    def test_zero_service_local_mode_is_preserved(self) -> None:
        config = self._config("docker-compose.yml", values={})
        services = config["services"]
        self.assertEqual(set(services), {"backend", "frontend"})
        environment = services["backend"]["environment"]
        self.assertEqual(environment["APP_ENV"], "development")
        self.assertTrue(environment["DATABASE_URL"].startswith("sqlite+pysqlite:///"))
        self.assertEqual(environment["EXPORT_JOB_INLINE_WORKER"], "true")

    def test_single_instance_production_mode_is_preserved(self) -> None:
        config = self._config("docker-compose.prod.yml")
        services = config["services"]
        self.assertEqual(set(services), {"backend", "frontend"})
        backend = services["backend"]
        environment = backend["environment"]
        self.assertEqual(environment["APP_ENV"], "production")
        self.assertEqual(environment["DATABASE_URL"], DATABASE_URL)
        self.assertEqual(environment["EXPORT_JOB_INLINE_WORKER"], "true")
        self.assertEqual(environment["AUTH_SECRET_KEY"], AUTH_SECRET)
        self.assertEqual(environment["UPLOAD_TEMP_DIR"], "/data/tmp/upload")
        self.assertEqual(environment["EXPORT_JOB_DIR"], "/data/tmp/export/jobs")

    def test_logging_privacy_contract(self) -> None:
        nginx = (REPO_ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
        log_line = next(
            line for line in nginx.splitlines() if line.startswith("log_format api_sanitized")
        )
        self.assertIn("escape=json", log_line)
        self.assertIn('"requestId":"$request_id"', log_line)
        self.assertIn('"method":"$request_method"', log_line)
        self.assertIn('"status":$status', log_line)
        for forbidden in (
            "$request ",
            "$request_uri",
            "$args",
            "$arg_",
            "$http_referer",
            "$http_user_agent",
            "$remote_addr",
        ):
            self.assertNotIn(forbidden, log_line)
        self.assertIn("access_log off;", nginx)
        self.assertIn("access_log /dev/stdout api_sanitized;", nginx)
        self.assertIn("proxy_set_header X-Request-ID $request_id;", nginx)
        self.assertIn("error_log /dev/stderr warn;", nginx)

        dockerfile = (REPO_ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("uvicorn-logging.json", dockerfile)
        self.assertIn("--no-access-log", dockerfile)
        self.assertIn("--log-config", dockerfile)

        log_config = json.loads(
            (REPO_ROOT / "backend" / "uvicorn-logging.json").read_text(encoding="utf-8")
        )
        self.assertEqual(log_config["loggers"]["uvicorn.access"]["handlers"], [])
        self.assertFalse(log_config["loggers"]["uvicorn.access"]["propagate"])
        self.assertEqual(log_config["loggers"]["app.telemetry"]["level"], "INFO")
        self.assertEqual(
            log_config["loggers"]["app.telemetry"]["handlers"], ["telemetry"]
        )

        prod = self._config("docker-compose.prod.yml")["services"]["backend"]
        multi = self._config(
            "docker-compose.multi.yml",
            profiles=("bootstrap", "migrate", "ops"),
        )["services"]["backend"]
        for backend in (prod, multi):
            command = " ".join(backend["command"])
            self.assertIn("--no-access-log", command)
            self.assertIn("--log-config /app/uvicorn-logging.json", command)
            self.assertEqual(backend["environment"]["TELEMETRY_LOG_REQUESTS"], "true")

        deployment_doc = (REPO_ROOT / "docs" / "extensions" / "deployment.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("--no-access-log", deployment_doc)
        self.assertIn("uvicorn-logging.json", deployment_doc)

    def test_proxy_and_image_static_contract(self) -> None:
        nginx = (REPO_ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
        self.assertIn("client_max_body_size 600m;", nginx)
        self.assertIn("proxy_request_buffering off;", nginx)
        self.assertIn("proxy_buffering off;", nginx)
        self.assertIn("proxy_set_header X-Forwarded-For $remote_addr;", nginx)
        self.assertIn("server backend:8000;", nginx)
        self.assertIn("proxy_read_timeout 1800s;", nginx)

        dockerfile = (REPO_ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn('pip install --no-cache-dir ".[postgres]"', dockerfile)

        prod_example = (REPO_ROOT / ".env.prod.example").read_text(encoding="utf-8")
        backend_example = (REPO_ROOT / "backend" / ".env.example").read_text(
            encoding="utf-8"
        )
        for example in (prod_example, backend_example):
            self.assertIn("AUTH_SECRET_KEY=\n", example)
            self.assertIn("ADMIN_PASSWORD=\n", example)
            self.assertNotIn("replace-with", example)
            self.assertNotIn("dev-insecure-secret-change-me", example)

        for filename in ("docker-compose.prod.yml", "docker-compose.multi.yml"):
            compose_text = (REPO_ROOT / filename).read_text(encoding="utf-8")
            self.assertNotIn("dev-insecure-secret-change-me", compose_text)
            self.assertNotIn("replace-with", compose_text)


if __name__ == "__main__":
    unittest.main()
