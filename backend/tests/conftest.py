"""pytest 全局隔离配置与 Hypothesis profile。

pytest 会在收集测试模块前加载本文件。这里刻意在**任何 app 模块导入之前**
完成测试环境锁定，防止 ``app.api.deps`` 导入时调用 ``load_app_env``，
或创建宿主默认 SQLite 文件。应用代码不会读取本文件的配置；
隔离只在测试进程内生效。
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
# 进程级测试隔离：必须位于所有 app.* 导入之前                                  #
# --------------------------------------------------------------------------- #

_TEST_ROOT = Path(tempfile.mkdtemp(prefix="file-upload-pytest-"))
_TEST_STORAGE_DIR = _TEST_ROOT / "storage"
_TEST_UPLOAD_DIR = _TEST_ROOT / "uploads"
_TEST_EXPORT_DIR = _TEST_ROOT / "exports"
_TEST_TMP_DIR = _TEST_ROOT / "tmp"
for _directory in (_TEST_STORAGE_DIR, _TEST_UPLOAD_DIR, _TEST_EXPORT_DIR, _TEST_TMP_DIR):
    _directory.mkdir(parents=True, exist_ok=True)

# 先清除可能来自宿主/CI 的真实连接配置，再写入测试专用值。
# 不使用 setdefault，确保测试结果不随宿主环境变化。
for _name in (
    "DATABASE_URL",
    "STORAGE_BACKEND",
    "STORAGE_DIR",
    "UPLOAD_TEMP_DIR",
    "EXPORT_TEMP_DIR",
    "AUTH_SECRET_KEY",
    "APP_ENV",
    "ENVIRONMENT",
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_USERNAME",
    "SMTP_PASSWORD",
    "SMTP_FROM",
    "SMTP_SENDER",
    "SMTP_PROXY",
    "SMTP_TLS",
    "SMTP_USE_TLS",
    "SMTP_ALLOW_INVALID_CERTS",
    "MINIO_ENDPOINT",
    "MINIO_ACCESS_KEY",
    "MINIO_SECRET_KEY",
    "MINIO_BUCKET",
    "MINIO_SECURE",
    "MINIO_REGION",
    "MINIO_NETWORK_TIMEOUT_SECONDS",
    "STORAGE_TIMEOUT_SECONDS",
    "STORAGE_IO_CONCURRENCY",
    "SUBMISSION_MAX_FILES",
    "SUBMISSION_MAX_TOTAL_MB",
    "SUBMISSION_MAX_REQUEST_MB",
    "SUBMISSION_CHUNK_SIZE_MB",
    "SUBMISSION_COMMENT_MAX_CHARS",
    "SUBMISSION_DOWNLOAD_TOKEN_SECONDS",
    "ASSIGNMENT_ARCHIVE_ENABLED",
    "ASSIGNMENT_ARCHIVE_CLEANUP_ENABLED",
    "ASSIGNMENT_ARCHIVE_REMINDER_ENABLED",
    "ASSIGNMENT_ARCHIVE_POLL_SECONDS",
    "ASSIGNMENT_ARCHIVE_LEASE_SECONDS",
    "ASSIGNMENT_ARCHIVE_CLEANUP_LEASE_SECONDS",
    "ASSIGNMENT_ARCHIVE_REMINDER_LEASE_SECONDS",
    "ASSIGNMENT_ARCHIVE_DELETION_LEASE_SECONDS",
    "ASSIGNMENT_ARCHIVE_CLEANUP_BATCH_SIZE",
    "ASSIGNMENT_ARCHIVE_REMINDER_MAX_ATTEMPTS",
    "ASSIGNMENT_ARCHIVE_RETRY_BASE_SECONDS",
    "ARCHIVE_TEMP_DIR",
    "ARCHIVE_MAX_BYTES",
    "ARCHIVE_CAPACITY_RESERVE_BYTES",
    "ARCHIVE_DOWNLOAD_TOKEN_SECONDS",
    "ARCHIVE_DOWNLOAD_LEASE_SECONDS",
    "EXPORT_MAX_MB",
    "EXPORT_TIMEOUT_SECONDS",
    "EXPORT_CHUNK_SIZE_MB",
    "ADMIN_ACCOUNT",
    "ADMIN_PASSWORD",
    "ADMIN_EMAIL",
    "ADMIN_NAME",
    "PYTEST_DOTENV_SENTINEL",
):
    os.environ.pop(_name, None)

TEST_DATABASE_URL = "sqlite+pysqlite:///:memory:"
TEST_AUTH_SECRET_KEY = "pytest-only-secret-key-0123456789-abcdef"
os.environ.update(
    {
        "DATABASE_URL": TEST_DATABASE_URL,
        "STORAGE_BACKEND": "local",
        "STORAGE_DIR": str(_TEST_STORAGE_DIR),
        "UPLOAD_TEMP_DIR": str(_TEST_UPLOAD_DIR),
        "EXPORT_TEMP_DIR": str(_TEST_EXPORT_DIR),
        "TMPDIR": str(_TEST_TMP_DIR),
        "AUTH_SECRET_KEY": TEST_AUTH_SECRET_KEY,
        "APP_ENV": "test",
        "ENVIRONMENT": "test",
        "SMTP_HOST": "127.0.0.1",
        "SMTP_PORT": "1",
        "SMTP_FROM": "pytest@example.invalid",
        "SMTP_TLS": "none",
        "SMTP_USE_TLS": "false",
        "MINIO_ENDPOINT": "127.0.0.1:1",
        "MINIO_ACCESS_KEY": "pytest-only",
        "MINIO_SECRET_KEY": "pytest-only",
        "MINIO_BUCKET": "pytest-only",
        "MINIO_SECURE": "false",
        "PYTEST_ISOLATION_ROOT": str(_TEST_ROOT),
    }
)
tempfile.tempdir = str(_TEST_TMP_DIR)

# 关键：先把 dotenv 加载入口替换成 no-op，再导入 app.api.deps。
# 这样即使开发者在 backend/ 下放置真实 .env，
# pytest 进程也不会读取其中变量。
import app.config as app_config  # noqa: E402

app_config.ENV_PATH = str(_TEST_ROOT / "disabled.env")
app_config.load_app_env = lambda: None

from app.adapters.email_service import EmailService  # noqa: E402
from app.adapters.storage_service import FakeStorageService  # noqa: E402
from app.api import deps as api_deps  # noqa: E402


async def _discard_email(recipient: str, body: str) -> None:
    """默认邮件替身：吞掉所有邮件，不连接 SMTP。"""
    return None


_FAKE_STORAGE = FakeStorageService()
_FAKE_EMAIL = EmailService(sender=_discard_email)

# 默认依赖也必须安全：任何遗漏 override 的测试
# 仍只使用内存存储与假邮件。
api_deps._default_storage_service = lambda: _FAKE_STORAGE
api_deps._default_email_service = lambda: _FAKE_EMAIL


def pytest_sessionfinish(session: Any, exitstatus: int) -> None:
    """测试结束后删除本次进程创建的临时数据库/存储/上传目录。"""
    shutil.rmtree(_TEST_ROOT, ignore_errors=True)


# --------------------------------------------------------------------------- #
# Hypothesis profile                                                            #
# --------------------------------------------------------------------------- #

from hypothesis import HealthCheck, settings  # noqa: E402

# 每个属性测试至少运行 100 次（design.md Testing Strategy 要求）。
MIN_EXAMPLES = 100

# 默认 profile：满足 >=100 次迭代的硬性要求。
settings.register_profile(
    "ci",
    max_examples=MIN_EXAMPLES,
    deadline=None,  # 关闭单例超时，避免 CI 抖动导致误报。
    suppress_health_check=[HealthCheck.too_slow],
)

# 开发期 profile：迭代更多，更易发现反例。
settings.register_profile(
    "dev",
    max_examples=500,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

# 快速 profile：本地烟雾验证使用（仍建议提交前跑 ci/dev）。
settings.register_profile(
    "fast",
    max_examples=25,
    deadline=None,
)

settings.load_profile(os.getenv("HYPOTHESIS_PROFILE", "ci"))
