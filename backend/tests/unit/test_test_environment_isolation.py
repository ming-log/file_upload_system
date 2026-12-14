"""验证 pytest 启动配置不会读取 dotenv 或创建伪生产文件。"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from app.adapters.email_service import EmailService
from app.adapters.storage_service import FakeStorageService
from app.api import deps
from app.config import ENV_PATH
from sqlalchemy import text


@pytest.mark.unit
def test_test_environment_uses_only_explicit_isolated_values() -> None:
    root = Path(os.environ["PYTEST_ISOLATION_ROOT"])
    assert os.environ["DATABASE_URL"] == "sqlite+pysqlite:///:memory:"
    assert os.environ["STORAGE_BACKEND"] == "local"
    assert os.environ["AUTH_SECRET_KEY"] == "pytest-only-secret-key-0123456789-abcdef"
    assert os.environ["APP_ENV"] == "test"
    assert os.environ["SMTP_HOST"] == "127.0.0.1"
    assert os.environ["SMTP_PORT"] == "1"
    for cleared in ("SMTP_PASSWORD", "SMTP_USERNAME", "SMTP_PROXY", "ADMIN_PASSWORD"):
        assert cleared not in os.environ

    expected_roots = {
        "STORAGE_DIR": root / "storage",
        "UPLOAD_TEMP_DIR": root / "uploads",
        "EXPORT_TEMP_DIR": root / "exports",
        "TMPDIR": root / "tmp",
    }
    for name, expected in expected_roots.items():
        assert Path(os.environ[name]).resolve() == expected.resolve()
        assert expected.resolve().is_relative_to(root.resolve())

    assert "PYTEST_DOTENV_SENTINEL" not in os.environ
    assert Path(ENV_PATH).name == "disabled.env"
    assert not Path(ENV_PATH).exists()


@pytest.mark.unit
def test_default_database_storage_and_email_are_in_memory_fakes() -> None:
    database_url = deps.get_engine().url
    assert database_url.get_backend_name() == "sqlite"
    assert database_url.database == ":memory:"
    assert isinstance(deps.get_storage_service(), FakeStorageService)

    email = deps.get_email_service()
    assert isinstance(email, EmailService)
    assert email._uses_default_sender is False

    storage = deps.get_storage_service()
    result = storage.save("isolation.txt", b"memory-only")
    assert result.ok is True
    assert result.storage_id in storage.objects


def _sha256(path: Path) -> str:
    """只对 pytest 临时目录内的哨兵计算摘要，不接触真实运行目录。"""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(64 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tree_snapshot(root: Path) -> dict[str, str]:
    """记录临时工作目录内所有目录与文件内容，用于前后比较。"""
    snapshot: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        snapshot[relative] = "dir" if path.is_dir() else _sha256(path)
    return snapshot


def _exercise_isolated_defaults() -> None:
    """触发默认数据库与存储，证明它们不会写入当前工作目录。"""
    url = deps.get_engine().url
    assert url.get_backend_name() == "sqlite"
    assert url.database == ":memory:"
    with deps.get_engine().connect() as connection:
        assert connection.execute(text("SELECT 1")).scalar_one() == 1

    storage = deps.get_storage_service()
    assert isinstance(storage, FakeStorageService)
    result = storage.save("working-directory-sentinel.txt", b"memory-only")
    assert result.ok is True


@pytest.mark.unit
def test_empty_temporary_working_directory_stays_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """临时工作目录原本为空时，隔离操作前后都必须保持为空。"""
    monkeypatch.chdir(tmp_path)
    before = _tree_snapshot(tmp_path)
    assert before == {}

    _exercise_isolated_defaults()

    after = _tree_snapshot(tmp_path)
    assert after == before
    assert not (tmp_path / "homework.db").exists()
    assert not (tmp_path / "uploaded_files").exists()


@pytest.mark.unit
def test_existing_pseudo_production_sentinels_are_never_modified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """预置伪库与上传哨兵时，隔离操作不得改动其内容或新增其它文件。"""
    monkeypatch.chdir(tmp_path)
    database_sentinel = tmp_path / "homework.db"
    upload_sentinel = tmp_path / "uploaded_files" / "untouched"
    upload_sentinel.parent.mkdir()
    database_sentinel.write_bytes(b"temporary-database-sentinel")
    upload_sentinel.write_bytes(b"temporary-upload-sentinel")

    database_hash = _sha256(database_sentinel)
    upload_hash = _sha256(upload_sentinel)
    before = _tree_snapshot(tmp_path)
    assert set(before) == {"homework.db", "uploaded_files", "uploaded_files/untouched"}

    _exercise_isolated_defaults()

    after = _tree_snapshot(tmp_path)
    assert after == before
    assert _sha256(database_sentinel) == database_hash
    assert _sha256(upload_sentinel) == upload_hash
    assert database_sentinel.read_bytes() == b"temporary-database-sentinel"
    assert upload_sentinel.read_bytes() == b"temporary-upload-sentinel"
