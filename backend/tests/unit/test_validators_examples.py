"""validators 纯函数的示例/边界测试（当前小写角色与时间口径）。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.core.errors import ErrorCode
from app.core.validators import (
    DEFAULT_FILE_SIZE_MB,
    normalize_max_file_size,
    validate_deadline,
    validate_email,
    validate_extension,
    validate_file_size,
    validate_length,
    validate_required,
    validate_role,
)


@pytest.mark.unit
@pytest.mark.parametrize("max_len", [50, 100])
def test_validate_length_at_limit_passes(max_len: int) -> None:
    assert validate_length("a" * max_len, max_len) is True


@pytest.mark.unit
@pytest.mark.parametrize("max_len", [50, 100])
def test_validate_length_one_over_limit_fails(max_len: int) -> None:
    assert validate_length("a" * (max_len + 1), max_len) is False


@pytest.mark.unit
def test_normalize_max_file_size_none_uses_default() -> None:
    assert normalize_max_file_size(None) == DEFAULT_FILE_SIZE_MB


@pytest.mark.unit
@pytest.mark.parametrize("email", ["a@b.com", "user.name@example.co.uk", "x@y.z"])
def test_validate_email_valid_examples(email: str) -> None:
    assert validate_email(email).ok is True


@pytest.mark.unit
@pytest.mark.parametrize("email", ["ab.com", "@b.com", "a@", "a@b", "a@@b.com"])
def test_validate_email_invalid_examples(email: str) -> None:
    result = validate_email(email)
    assert result.ok is False
    assert result.error_code is ErrorCode.INVALID_EMAIL_FORMAT


@pytest.mark.unit
@pytest.mark.parametrize("role", ["admin", "teacher", "student"])
def test_validate_role_valid(role: str) -> None:
    assert validate_role(role).ok is True


@pytest.mark.unit
@pytest.mark.parametrize("role", ["Admin", "Teacher", "Student", ""])
def test_validate_role_invalid(role: str) -> None:
    result = validate_role(role)
    assert result.ok is False
    assert result.error_code is ErrorCode.INVALID_ROLE


@pytest.mark.unit
def test_validate_extension_case_insensitive_pass() -> None:
    assert validate_extension("report.PDF", frozenset({"pdf"})).ok is True


@pytest.mark.unit
@pytest.mark.parametrize("filename", ["report.exe", "report"])
def test_validate_extension_rejected(filename: str) -> None:
    result = validate_extension(filename, frozenset({"pdf"}))
    assert result.ok is False
    assert result.error_code is ErrorCode.EXTENSION_NOT_ALLOWED


@pytest.mark.unit
def test_validate_required_truthy_and_falsy() -> None:
    assert validate_required("x") is True
    for value in ("", "   ", None):
        assert validate_required(value) is False


@pytest.mark.unit
def test_file_size_and_deadline_boundaries() -> None:
    limit = 5 * 1024 * 1024
    assert validate_file_size(limit, 5).ok is True
    assert validate_file_size(limit + 1, 5).error_code is ErrorCode.FILE_TOO_LARGE
    assert validate_file_size(0, 5).error_code is ErrorCode.EMPTY_FILE

    now = datetime(2024, 1, 1, 12)
    assert validate_deadline(now + timedelta(seconds=1), now).ok is True
    assert validate_deadline(now, now).error_code is ErrorCode.INVALID_DEADLINE
