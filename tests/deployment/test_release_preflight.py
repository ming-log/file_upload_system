"""``ops/release/preflight.py`` 的合成正反例与 Compose 解释测试。

所有环境文件均在私有临时目录中即时生成；测试不读取仓库或宿主机的
``.env``/``.env.prod``，不启动容器，也不访问真实服务。Compose 测试只执行
隔离的 ``docker compose config``。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
PREFLIGHT = REPO_ROOT / "ops" / "release" / "preflight.py"

AUTH_SECRET = "Q7m2vN8xR4pT6yK9cW3zH5jF1sD0aB8eG2uL6iP4"
ADMIN_PASSWORD = "Xk9! mQ2#vR7 nT4p Z8sL"
PG_PASSWORD = "SyntheticPg!Pass20261214"
SMTP_PASSWORD = "SyntheticSmtp!20261214"
MINIO_SECRET = "SyntheticMinioSecret!20261214"
EXTERNAL_PG_PASSWORD = "ExternalPg!Pass20261214"
DECOY_HOST_SECRET = "HostDecoySecret0123456789abcdefXYZ"


def single_env(**overrides: str) -> str:
    values = {
        "APP_ENV": "production",
        "FRONTEND_PORT": "18880",
        "CORS_ORIGINS": '"https://release-check.internal"',
        "AUTH_SECRET_KEY": f'"{AUTH_SECRET}"',
        "AUTH_LEGACY_JWT_COMPAT": "false",
        "ADMIN_ACCOUNT": "release-admin",
        "ADMIN_PASSWORD": f"'{ADMIN_PASSWORD}'",
        "ADMIN_EMAIL": "admin@release-check.internal",
        "ADMIN_NAME": "Synthetic Release Admin",
        "DATABASE_URL": "sqlite+pysqlite:////data/homework.db",
        "DATABASE_POOL_SIZE": "5",
        "DATABASE_MAX_OVERFLOW": "10",
        "DATABASE_POOL_RECYCLE_SECONDS": "1800",
        "STORAGE_BACKEND": "local",
        "STORAGE_DIR": "/data/uploaded_files",
        "SUBMISSION_MAX_FILES": "10",
        "SUBMISSION_MAX_TOTAL_MB": "550",
        "SUBMISSION_MAX_REQUEST_MB": "600",
        "SUBMISSION_CHUNK_SIZE_MB": "1",
        "SUBMISSION_COMMENT_MAX_CHARS": "5000",
        "SUBMISSION_RESUME_CHUNK_MB": "4",
        "SUBMISSION_RESUME_MAX_CHUNKS": "10000",
        "SUBMISSION_RESUME_TTL_SECONDS": "86400",
        "STORAGE_TIMEOUT_SECONDS": "30",
        "STORAGE_IO_CONCURRENCY": "4",
        "TMPDIR": "/data/tmp",
        "UPLOAD_TEMP_DIR": "/data/tmp/upload",
        "EXPORT_TEMP_DIR": "/data/tmp/export",
        "EXPORT_JOB_DIR": "/data/tmp/export/jobs",
        "EXPORT_MAX_MB": "1024",
        "EXPORT_TIMEOUT_SECONDS": "1800",
        "EXPORT_CHUNK_SIZE_MB": "1",
        "EXPORT_JOB_RETENTION_HOURS": "72",
        "EXPORT_JOB_LEASE_SECONDS": "",
        "EXPORT_JOB_MAX_ATTEMPTS": "3",
        "EXPORT_JOB_DOWNLOAD_TOKEN_SECONDS": "120",
        "EXPORT_JOB_DISK_RESERVE_MB": "256",
        "EXPORT_JOB_INLINE_WORKER": "true",
        "EXPORT_JOB_INLINE_CONCURRENCY": "1",
        "MAINTENANCE_STATE_DIR": "/data/tmp/maintenance",
        "MAINTENANCE_ORPHAN_RETENTION_SECONDS": "86400",
        "MAINTENANCE_TASK_MAX_ATTEMPTS": "8",
        "MAINTENANCE_TASK_LEASE_SECONDS": "300",
        "SMTP_HOST": "",
        "SMTP_PORT": "465",
        "SMTP_USERNAME": "",
        "SMTP_PASSWORD": "",
        "SMTP_FROM": "",
        "SMTP_TLS": "auto",
        "SMTP_ALLOW_INVALID_CERTS": "false",
        "SMTP_PROXY": "",
    }
    values.update(overrides)
    return "".join(f"{key}={value}\n" for key, value in values.items())


def multi_env(**overrides: str) -> str:
    database_url = (
        "postgresql+psycopg://homework:SyntheticPg%21Pass20261214@"
        "postgres:5432/homework"
    )
    values = {
        "APP_ENV": "production",
        "FRONTEND_PORT": "18881",
        "CORS_ORIGINS": "https://release-check.internal",
        "AUTH_SECRET_KEY": AUTH_SECRET,
        "AUTH_LEGACY_JWT_COMPAT": "false",
        "ADMIN_ACCOUNT": "release-admin",
        "ADMIN_PASSWORD": ADMIN_PASSWORD,
        "ADMIN_EMAIL": "admin@release-check.internal",
        "ADMIN_NAME": "Synthetic Release Admin",
        "DATABASE_URL": database_url,
        "POSTGRES_DB": "homework",
        "POSTGRES_USER": "homework",
        "POSTGRES_PASSWORD": PG_PASSWORD,
        "BACKEND_REPLICAS": "2",
        "EXPORT_WORKER_CONCURRENCY": "2",
        "EXPORT_WORKER_POLL_SECONDS": "5",
        "DATABASE_POOL_SIZE": "5",
        "DATABASE_MAX_OVERFLOW": "10",
        "DATABASE_POOL_RECYCLE_SECONDS": "1800",
        "STORAGE_BACKEND": "local",
        "SUBMISSION_MAX_FILES": "10",
        "SUBMISSION_MAX_TOTAL_MB": "550",
        "SUBMISSION_MAX_REQUEST_MB": "600",
        "SUBMISSION_CHUNK_SIZE_MB": "1",
        "SUBMISSION_COMMENT_MAX_CHARS": "5000",
        "SUBMISSION_RESUME_CHUNK_MB": "4",
        "SUBMISSION_RESUME_MAX_CHUNKS": "10000",
        "SUBMISSION_RESUME_TTL_SECONDS": "86400",
        "STORAGE_TIMEOUT_SECONDS": "30",
        "STORAGE_IO_CONCURRENCY": "4",
        "EXPORT_MAX_MB": "1024",
        "EXPORT_TIMEOUT_SECONDS": "1800",
        "EXPORT_CHUNK_SIZE_MB": "1",
        "EXPORT_JOB_RETENTION_HOURS": "72",
        "EXPORT_JOB_LEASE_SECONDS": "",
        "EXPORT_JOB_MAX_ATTEMPTS": "3",
        "EXPORT_JOB_DOWNLOAD_TOKEN_SECONDS": "120",
        "EXPORT_JOB_DISK_RESERVE_MB": "256",
        "EXPORT_JOB_INLINE_WORKER": "false",
        "EXPORT_JOB_INLINE_CONCURRENCY": "1",
        "MAINTENANCE_ORPHAN_RETENTION_SECONDS": "86400",
        "MAINTENANCE_TASK_MAX_ATTEMPTS": "8",
        "MAINTENANCE_TASK_LEASE_SECONDS": "300",
        "SMTP_HOST": "smtp.release-check.internal",
        "SMTP_PORT": "587",
        "SMTP_USERNAME": "",
        "SMTP_PASSWORD": "",
        "SMTP_FROM": "no-reply@release-check.internal",
        "SMTP_TLS": "starttls",
        "SMTP_ALLOW_INVALID_CERTS": "false",
        "SMTP_PROXY": "",
    }
    values.update(overrides)
    return "".join(f"{key}={value}\n" for key, value in values.items())


class PreflightCLITests(unittest.TestCase):
    def _run_cli(
        self,
        env_text: str,
        *,
        mode: str = "single",
        file_mode: int = 0o600,
        process_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory(prefix="fus-preflight-test-") as tmp:
            root = Path(tmp)
            env_file = root / "synthetic.env"
            env_file.write_text(env_text, encoding="utf-8")
            env_file.chmod(file_mode)
            child_env = {
                "HOME": tmp,
                "LANG": "C.UTF-8",
                "PATH": "/usr/bin:/bin",
            }
            if process_env:
                child_env.update(process_env)
            return subprocess.run(
                [
                    sys.executable,
                    str(PREFLIGHT),
                    "--mode",
                    mode,
                    "--env-file",
                    str(env_file),
                ],
                cwd=tmp,
                env=child_env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )

    @staticmethod
    def _output(result: subprocess.CompletedProcess[str]) -> str:
        return result.stdout + result.stderr

    @staticmethod
    def _assert_values_absent(
        test: unittest.TestCase, output: str, values: tuple[str, ...]
    ) -> None:
        for value in values:
            test.assertNotIn(value, output)

    def test_single_and_multi_synthetic_positive_cases_are_redacted(self) -> None:
        single = self._run_cli(single_env(ADMIN_ACCOUNT="admin"))
        self.assertEqual(single.returncode, 0, self._output(single))
        self.assertIn("静态预检通过", single.stdout)
        self.assertIn("文件权限：0600", single.stdout)
        self._assert_values_absent(
            self,
            self._output(single),
            (AUTH_SECRET, ADMIN_PASSWORD, PG_PASSWORD),
        )

        multi = self._run_cli(multi_env(), mode="multi")
        self.assertEqual(multi.returncode, 0, self._output(multi))
        self.assertIn("静态预检通过", multi.stdout)
        self.assertIn("M_SMTP_NO_AUTH", multi.stdout)
        self._assert_values_absent(
            self,
            self._output(multi),
            (AUTH_SECRET, ADMIN_PASSWORD, PG_PASSWORD),
        )

    def test_quoted_values_and_inline_comments_are_not_shell_expanded(self) -> None:
        env = single_env(
            ADMIN_PASSWORD="'Xk9! mQ2#vR7 nT4p $Z8sL' # literal comment",
            AUTH_SECRET_KEY=f"'{AUTH_SECRET} $literal#suffix'",
            CORS_ORIGINS='"https://release-check.internal"  # comment',
        )
        result = self._run_cli(env)
        self.assertEqual(result.returncode, 0, self._output(result))
        self.assertNotIn("$Z8sL", result.stdout)
        self.assertNotIn("$literal", result.stdout)

    def test_host_environment_and_unresolved_references_are_ignored(self) -> None:
        missing = single_env()
        missing = "\n".join(
            line for line in missing.splitlines() if not line.startswith("AUTH_SECRET_KEY=")
        ) + "\n"
        result = self._run_cli(
            missing,
            process_env={"AUTH_SECRET_KEY": DECOY_HOST_SECRET},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("AUTH_SECRET_KEY", result.stdout)
        self.assertNotIn(DECOY_HOST_SECRET, self._output(result))

        unresolved = single_env(AUTH_SECRET_KEY='"${HOST_AUTH_VALUE}"')
        result = self._run_cli(
            unresolved,
            process_env={"HOST_AUTH_VALUE": DECOY_HOST_SECRET},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("变量展开", result.stdout)
        self.assertNotIn(DECOY_HOST_SECRET, self._output(result))

        literal_substitution = single_env(ADMIN_PASSWORD="'$(not-executed) # literal'")
        result = self._run_cli(literal_substitution)
        self.assertEqual(result.returncode, 0, self._output(result))

        expanded_substitution = single_env(ADMIN_PASSWORD='"$(not-executed)"')
        result = self._run_cli(expanded_substitution)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("变量展开", result.stdout)

    def test_duplicate_parse_errors_and_unsafe_file_modes_fail_closed(self) -> None:
        duplicate = single_env() + f"AUTH_SECRET_KEY={AUTH_SECRET}SECOND\n"
        result = self._run_cli(duplicate)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("重复或大小写歧义", result.stdout)
        self.assertNotIn(AUTH_SECRET, self._output(result))

        unclosed = single_env().replace(
            f"ADMIN_PASSWORD='{ADMIN_PASSWORD}'",
            "ADMIN_PASSWORD='unterminated",
        )
        result = self._run_cli(unclosed)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("单引号未闭合", result.stdout)
        self.assertNotIn("unterminated", self._output(result))

        result = self._run_cli(single_env(), file_mode=0o644)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("权限过宽", result.stdout)
        self._assert_values_absent(self, self._output(result), (AUTH_SECRET, ADMIN_PASSWORD))

        with tempfile.TemporaryDirectory(prefix="fus-preflight-link-") as tmp:
            root = Path(tmp)
            target = root / "target.env"
            target.write_text(single_env(), encoding="utf-8")
            target.chmod(0o600)
            link = root / "linked.env"
            link.symlink_to(target)
            result = subprocess.run(
                [sys.executable, str(PREFLIGHT), "--mode", "single", "--env-file", str(link)],
                cwd=tmp,
                env={"HOME": tmp, "LANG": "C.UTF-8", "PATH": "/usr/bin:/bin"},
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("符号链接", result.stdout)
            self._assert_values_absent(self, self._output(result), (AUTH_SECRET, ADMIN_PASSWORD))

    def test_weak_placeholder_and_reused_admin_secret_fails_closed(self) -> None:
        weak_auth = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        placeholder_admin = "replace-with-a-strong-password"
        env = single_env(
            AUTH_SECRET_KEY=weak_auth,
            ADMIN_PASSWORD=placeholder_admin,
        )
        result = self._run_cli(env)
        output = self._output(result)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("E_SECRET_DIVERSITY_AUTH_SECRET_KEY", output)
        self.assertIn("E_SECRET_PLACEHOLDER_ADMIN_PASSWORD", output)
        self._assert_values_absent(self, output, (weak_auth, placeholder_admin))

        reused = single_env(
            AUTH_SECRET_KEY=AUTH_SECRET,
            ADMIN_PASSWORD=AUTH_SECRET,
        )
        result = self._run_cli(reused)
        output = self._output(result)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("E_SECRET_REUSE", output)
        self.assertNotIn(AUTH_SECRET, output)

    def test_cors_smtp_database_and_secret_failures_are_redacted(self) -> None:
        leak_values = (
            "LEAKAUTH0123456789abcdefghijklmnop",
            "LEAKCORS",
            "leak-smtp-user",
            "LEAKSMTPPASSWORD",
            "leak-db-user",
            "leak-db-pass",
        )
        env = single_env(
            AUTH_SECRET_KEY="LEAKAUTH0123456789abcdefghijklmnop",
            ADMIN_PASSWORD="LEAKAUTH0123456789abcdefghijklmnop",
            CORS_ORIGINS="http://leak-cors.invalid",
            SMTP_HOST="smtp.leak-check.internal",
            SMTP_PORT="25",
            SMTP_USERNAME=leak_values[2],
            SMTP_PASSWORD="",
            SMTP_FROM="no-reply@release-check.internal",
            SMTP_TLS="auto",
            SMTP_ALLOW_INVALID_CERTS="true",
            DATABASE_URL=f"postgresql://{leak_values[4]}:{leak_values[5]}@leak-db.invalid/db",
        )
        result = self._run_cli(env)
        output = self._output(result)
        self.assertNotEqual(result.returncode, 0)
        for marker in (
            "E_CORS_HTTPS",
            "E_SMTP_AUTH_PAIR",
            "E_SMTP_INVALID_CERTS",
            "E_DB_DRIVER",
            "E_SECRET_REUSE",
        ):
            self.assertIn(marker, output)
        self._assert_values_absent(self, output, leak_values)

    def test_external_postgres_percent_encoding_and_secret_independence(self) -> None:
        reused = single_env(
            DATABASE_URL=(
                "postgresql+psycopg://dbuser:"
                f"{AUTH_SECRET}@db.release-check.internal:5432/homework"
            )
        )
        result = self._run_cli(reused)
        output = self._output(result)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("E_SECRET_REUSE", output)
        self.assertNotIn(AUTH_SECRET, output)

        malformed = single_env(
            DATABASE_URL=(
                "postgresql+psycopg://dbuser:bad%ZZpass@"
                "db.release-check.internal:5432/homework"
            )
        )
        result = self._run_cli(malformed)
        output = self._output(result)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("E_DB_PERCENT", output)
        self.assertNotIn("bad%ZZpass", output)

    def test_external_postgres_tls_query_allowlist_positive_cases(self) -> None:
        base = (
            "postgresql+psycopg://dbuser:ExternalPg%21Pass20261214@"
            "db.release-check.internal:5432/homework"
        )
        verify_full = single_env(
            DATABASE_URL=(
                base
                + "?sslmode=verify-full"
                "&sslrootcert=%2Fdata%2Fcerts%2Fpg-ca.pem"
                "&ssl_min_protocol_version=TLSv1.2"
            )
        )
        result = self._run_cli(verify_full)
        output = self._output(result)
        self.assertEqual(result.returncode, 0, output)
        self.assertNotIn("M_PG_TLS_UNSPECIFIED", output)
        self.assertNotIn("M_PG_TLS_NO_VERIFY", output)
        self._assert_values_absent(
            self,
            output,
            (EXTERNAL_PG_PASSWORD, "/data/certs/pg-ca.pem", "db.release-check.internal"),
        )

        verify_ca = self._run_cli(
            single_env(DATABASE_URL=base + "?sslmode=verify-ca")
        )
        output = self._output(verify_ca)
        self.assertEqual(verify_ca.returncode, 0, output)
        self.assertIn("M_PG_TLS_NO_HOSTNAME", output)

        require_only = self._run_cli(
            single_env(DATABASE_URL=base + "?sslmode=require")
        )
        output = self._output(require_only)
        self.assertEqual(require_only.returncode, 0, output)
        self.assertIn("M_PG_TLS_NO_VERIFY", output)

        unspecified = self._run_cli(single_env(DATABASE_URL=base))
        output = self._output(unspecified)
        self.assertEqual(unspecified.returncode, 0, output)
        self.assertIn("M_PG_TLS_UNSPECIFIED", output)

    def test_external_postgres_tls_query_rejects_plaintext_and_ambiguous_overrides(self) -> None:
        base = (
            "postgresql+psycopg://dbuser:ExternalPg%21Pass20261214@"
            "db.release-check.internal:5432/homework"
        )
        for sslmode in ("disable", "allow", "prefer"):
            with self.subTest(sslmode=sslmode):
                result = self._run_cli(
                    single_env(DATABASE_URL=base + f"?sslmode={sslmode}")
                )
                output = self._output(result)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("E_PG_TLS_DOWNGRADE", output)
                self.assertNotIn(EXTERNAL_PG_PASSWORD, output)

        ambiguous = (
            base
            + "?h%6fst=override-host-value"
            "&sslmode=verify-full"
            "&sslmode=require"
            "&application_name=synthetic-query-value"
            "&sslrootcert=relative-ca.pem"
            "&ssl_min_protocol_version=TLSv1.3"
            "&ssl_max_protocol_version=TLSv1.2"
        )
        result = self._run_cli(single_env(DATABASE_URL=ambiguous))
        output = self._output(result)
        self.assertNotEqual(result.returncode, 0)
        for marker in (
            "E_PG_QUERY_IDENTITY",
            "E_PG_QUERY_DUPLICATE",
            "E_PG_QUERY_UNSUPPORTED",
            "E_PG_TLS_PATH_sslrootcert",
            "E_PG_TLS_VERSION_RANGE",
        ):
            self.assertIn(marker, output)
        self._assert_values_absent(
            self,
            output,
            (
                EXTERNAL_PG_PASSWORD,
                "override-host-value",
                "synthetic-query-value",
                "relative-ca.pem",
            ),
        )

        multi_query = self._run_cli(
            multi_env(
                DATABASE_URL=(
                    "postgresql+psycopg://homework:SyntheticPg%21Pass20261214@"
                    "postgres:5432/homework?sslmode=verify-full"
                )
            ),
            mode="multi",
        )
        self.assertNotEqual(multi_query.returncode, 0)
        self.assertIn("E_DB_QUERY_MULTI", self._output(multi_query))

    def test_disabled_gray_observability_cannot_pass(self) -> None:
        disabled = self._run_cli(single_env(TELEMETRY_ENABLED="false"))
        output = self._output(disabled)
        self.assertNotEqual(disabled.returncode, 0)
        self.assertIn("E_GRAY_OBSERVABILITY", output)
        self.assertIn("无法放行", output)

        requests_off = self._run_cli(single_env(TELEMETRY_LOG_REQUESTS="false"))
        output = self._output(requests_off)
        self.assertNotEqual(requests_off.returncode, 0)
        self.assertIn("E_GRAY_OBSERVABILITY_REQUESTS", output)
        self.assertIn("无法放行", output)

    def test_upload_proxy_export_path_and_mode_relationships_fail(self) -> None:
        env = single_env(
            SUBMISSION_MAX_REQUEST_MB="700",
            SUBMISSION_MAX_TOTAL_MB="800",
            SUBMISSION_CHUNK_SIZE_MB="900",
            STORAGE_DIR="/tmp/leak-storage",
            EXPORT_TIMEOUT_SECONDS="1800",
            EXPORT_JOB_LEASE_SECONDS="100",
            EXPORT_JOB_INLINE_WORKER="false",
        )
        result = self._run_cli(env)
        output = self._output(result)
        self.assertNotEqual(result.returncode, 0)
        for marker in (
            "E_REQUEST_PROXY",
            "E_UPLOAD_TOTAL_REQUEST",
            "E_UPLOAD_CHUNK",
            "E_STORAGE_VOLUME",
            "E_EXPORT_LEASE",
            "E_SINGLE_INLINE_DISABLED",
        ):
            self.assertIn(marker, output)
        self.assertNotIn("leak-storage", output)

        multi = self._run_cli(
            multi_env(DATABASE_URL="sqlite+pysqlite:////data/homework.db", BACKEND_REPLICAS="1"),
            mode="multi",
        )
        output = self._output(multi)
        self.assertNotEqual(multi.returncode, 0)
        self.assertIn("E_DB_MULTI_SQLITE", output)
        self.assertIn("BACKEND_REPLICAS", output)

    def test_multi_postgres_url_must_match_service_values(self) -> None:
        mismatched = multi_env(
            DATABASE_URL=(
                "postgresql+psycopg://different:SyntheticPg%21Pass20261214@"
                "postgres:5432/otherdb"
            )
        )
        result = self._run_cli(mismatched, mode="multi")
        output = self._output(result)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("E_DB_USER_MISMATCH", output)
        self.assertIn("E_DB_NAME_MISMATCH", output)
        self.assertNotIn("SyntheticPg", output)

        wrong_host = multi_env(
            DATABASE_URL=(
                "postgresql+psycopg://homework:SyntheticPg%21Pass20261214@"
                "database:5432/homework"
            )
        )
        result = self._run_cli(wrong_host, mode="multi")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("E_DB_MULTI_HOST", self._output(result))

    def test_smtp_authenticated_and_minio_positive_configuration(self) -> None:
        env = multi_env(
            STORAGE_BACKEND="minio",
            MINIO_ENDPOINT="https://minio.release-check.internal",
            MINIO_ACCESS_KEY="synthetic-access-key",
            MINIO_SECRET_KEY=MINIO_SECRET,
            MINIO_BUCKET="release-preflight",
            MINIO_SECURE="true",
            MINIO_NETWORK_TIMEOUT_SECONDS="30",
            SMTP_USERNAME="synthetic-smtp-user",
            SMTP_PASSWORD=f"'{SMTP_PASSWORD}'",
        )
        result = self._run_cli(env, mode="multi")
        self.assertEqual(result.returncode, 0, self._output(result))
        self.assertIn("M_MINIO_TLS", result.stdout)
        self.assertIn("M_SMTP_TLS", result.stdout)
        self._assert_values_absent(
            self,
            self._output(result),
            (AUTH_SECRET, ADMIN_PASSWORD, PG_PASSWORD, SMTP_PASSWORD, MINIO_SECRET),
        )

    def test_multi_minio_defaults_and_plain_http_are_rejected(self) -> None:
        env = multi_env(
            STORAGE_BACKEND="minio",
            MINIO_ENDPOINT="http://minio.release-check.internal",
            MINIO_ACCESS_KEY="minioadmin",
            MINIO_SECRET_KEY="minioadmin",
            MINIO_BUCKET="Bad Bucket",
            MINIO_SECURE="false",
        )
        result = self._run_cli(env, mode="multi")
        output = self._output(result)
        self.assertNotEqual(result.returncode, 0)
        for marker in (
            "E_MINIO_ACCESS_PLACEHOLDER",
            "E_SECRET_LENGTH_MINIO_SECRET_KEY",
            "E_MINIO_HTTPS",
            "E_MINIO_BUCKET",
            "E_MINIO_SECURE",
        ):
            self.assertIn(marker, output)
        self.assertNotIn("minioadmin", output)

    def test_legacy_jwt_is_flagged_for_manual_window_and_invalid_bool_fails(self) -> None:
        enabled = self._run_cli(single_env(AUTH_LEGACY_JWT_COMPAT="true"))
        output = self._output(enabled)
        self.assertEqual(enabled.returncode, 0, output)
        self.assertIn("W_LEGACY_JWT", output)
        self.assertIn("M_LEGACY_JWT", output)
        self.assertIn("不代表生产环境验收或发布批准", output)

        invalid = self._run_cli(single_env(AUTH_LEGACY_JWT_COMPAT="sometimes"))
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("E_BOOL_AUTH_LEGACY_JWT_COMPAT", self._output(invalid))

    def test_typo_and_conflicting_production_mode_do_not_pass(self) -> None:
        typo = single_env()
        typo = "\n".join(
            line for line in typo.splitlines() if not line.startswith("CORS_ORIGINS=")
        ) + "\nCORS_ORIGN=https://release-check.internal\n"
        result = self._run_cli(typo)
        output = self._output(result)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("E_REQUIRED_CORS_ORIGINS", output)
        self.assertIn("W_UNKNOWN_CORS_ORIGN", output)
        self.assertNotIn("release-check.internal", output)

        conflict = self._run_cli(single_env(APP_ENV="development"))
        self.assertNotEqual(conflict.returncode, 0)
        self.assertIn("E_APP_ENV_CONFLICT", self._output(conflict))

    def test_cli_source_has_no_environment_discovery_or_shell_execution(self) -> None:
        source = PREFLIGHT.read_text(encoding="utf-8")
        for forbidden in (
            "os.environ",
            "load_dotenv",
            "dotenv_values",
            "subprocess",
            "os.system",
            "Popen(",
            "shell=True",
            "eval(",
            "exec(",
            "socket.",
            "urllib.request",
            "requests.",
        ):
            self.assertNotIn(forbidden, source)


class ComposeInterpretationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.docker = shutil.which("docker")
        if cls.docker is None:
            raise unittest.SkipTest("docker compose is not installed")

    def _compose_config(
        self,
        filename: str,
        env_text: str,
        *,
        extra_process_env: dict[str, str] | None = None,
    ) -> dict:
        with tempfile.TemporaryDirectory(prefix="fus-preflight-compose-") as tmp:
            root = Path(tmp)
            env_file = root / "synthetic.env"
            env_file.write_text(env_text, encoding="utf-8")
            env_file.chmod(0o600)
            command = [
                self.docker,
                "compose",
                "-p",
                "fus-preflight-compose-test",
                "-f",
                str(REPO_ROOT / filename),
                "--env-file",
                str(env_file),
                "config",
                "--no-env-resolution",
                "--format",
                "json",
            ]
            process_env = {
                "PATH": "/usr/bin:/bin",
                "HOME": tmp,
                "XDG_RUNTIME_DIR": tmp,
                "COMPOSE_DISABLE_ENV_FILE": "1",
            }
            if extra_process_env:
                process_env.update(extra_process_env)
            result = subprocess.run(
                command,
                cwd=root,
                env=process_env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

    @staticmethod
    def _run_preflight(env_text: str, mode: str) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory(prefix="fus-preflight-compose-cli-") as tmp:
            root = Path(tmp)
            env_file = root / "synthetic.env"
            env_file.write_text(env_text, encoding="utf-8")
            env_file.chmod(0o600)
            return subprocess.run(
                [sys.executable, str(PREFLIGHT), "--mode", mode, "--env-file", str(env_file)],
                cwd=root,
                env={"HOME": tmp, "LANG": "C.UTF-8", "PATH": "/usr/bin:/bin"},
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )

    def test_compose_process_environment_overrides_explicit_env_file(self) -> None:
        file_secret = "ComposeFileSecret0123456789abcdef"
        process_secret = "ComposeProcessSecret9876543210fedcba"
        text = single_env(AUTH_SECRET_KEY=file_secret)
        config = self._compose_config(
            "docker-compose.prod.yml",
            text,
            extra_process_env={"AUTH_SECRET_KEY": process_secret},
        )
        actual = config["services"]["backend"]["environment"]["AUTH_SECRET_KEY"]
        self.assertEqual(actual, process_secret)
        self.assertNotEqual(actual, file_secret)

    def test_single_compose_interpretation_matches_preflight_inputs(self) -> None:
        text = single_env()
        config = self._compose_config("docker-compose.prod.yml", text)
        backend = config["services"]["backend"]
        environment = backend["environment"]
        self.assertEqual(environment["APP_ENV"], "production")
        self.assertEqual(environment["AUTH_SECRET_KEY"], AUTH_SECRET)
        self.assertEqual(environment["ADMIN_PASSWORD"], ADMIN_PASSWORD)
        self.assertEqual(environment["CORS_ORIGINS"], "https://release-check.internal")
        self.assertEqual(environment["EXPORT_JOB_INLINE_WORKER"], "true")
        self.assertEqual(environment["UPLOAD_TEMP_DIR"], "/data/tmp/upload")
        self.assertEqual(environment["EXPORT_JOB_DIR"], "/data/tmp/export/jobs")
        result = self._run_preflight(text, "single")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(AUTH_SECRET, result.stdout + result.stderr)
        self.assertNotIn(ADMIN_PASSWORD, result.stdout + result.stderr)

    def test_multi_compose_interpretation_matches_preflight_inputs(self) -> None:
        text = multi_env()
        config = self._compose_config("docker-compose.multi.yml", text)
        backend = config["services"]["backend"]
        worker = config["services"]["export-worker"]
        backend_environment = backend["environment"]
        worker_environment = worker["environment"]
        self.assertEqual(backend_environment["APP_ENV"], "production")
        self.assertEqual(backend["deploy"]["replicas"], 2)
        self.assertEqual(
            backend_environment["AUTH_SECRET_KEY"],
            worker_environment["AUTH_SECRET_KEY"],
        )
        self.assertEqual(
            backend_environment["DATABASE_URL"], worker_environment["DATABASE_URL"]
        )
        self.assertEqual(backend_environment["EXPORT_JOB_INLINE_WORKER"], "false")
        self.assertEqual(backend_environment["UPLOAD_TEMP_DIR"], "/data/tmp/upload")
        self.assertEqual(worker_environment["UPLOAD_TEMP_DIR"], "/data/tmp/upload")
        self.assertEqual(worker_environment["EXPORT_JOB_DIR"], "/data/tmp/export/jobs")
        self.assertEqual(backend_environment["SMTP_USERNAME"], "")
        self.assertEqual(backend_environment["SMTP_PASSWORD"], "")
        self.assertNotIn("ports", config["services"]["postgres"])
        self.assertNotIn("ports", backend)
        result = self._run_preflight(text, "multi")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(PG_PASSWORD, result.stdout + result.stderr)

    def test_multi_fixed_paths_and_inline_worker_are_reported_as_not_effective(self) -> None:
        text = multi_env(
            TMPDIR="/tmp/ignored-runtime-directory",
            EXPORT_JOB_INLINE_WORKER="true",
            EXPORT_JOB_INLINE_CONCURRENCY="3",
        )
        config = self._compose_config("docker-compose.multi.yml", text)
        environment = config["services"]["backend"]["environment"]
        self.assertEqual(environment["TMPDIR"], "/data/tmp")
        self.assertEqual(environment["EXPORT_JOB_INLINE_WORKER"], "false")
        result = self._run_preflight(text, "multi")
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("W_MULTI_FIXED_TMPDIR", output)
        self.assertIn("W_MULTI_INLINE_IGNORED", output)
        self.assertIn("W_MULTI_INLINE_CONCURRENCY_IGNORED", output)
        self.assertNotIn("/tmp/ignored-runtime-directory", output)

    def test_repository_proxy_boundary_matches_preflight_contract(self) -> None:
        nginx = (REPO_ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
        self.assertIn("client_max_body_size 600m;", nginx)
        self.assertIn("proxy_read_timeout 1800s;", nginx)
        self.assertIn("proxy_request_buffering off;", nginx)

    def test_compose_pins_production_while_preflight_rejects_conflicting_env(self) -> None:
        text = single_env(APP_ENV="development")
        config = self._compose_config("docker-compose.prod.yml", text)
        self.assertEqual(config["services"]["backend"]["environment"]["APP_ENV"], "production")
        result = self._run_preflight(text, "single")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("E_APP_ENV_CONFLICT", result.stdout)


if __name__ == "__main__":
    unittest.main()
