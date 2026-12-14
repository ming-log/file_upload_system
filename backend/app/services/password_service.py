"""密码哈希与兼容校验辅助。

新写入的密码统一使用 Argon2id。历史数据中的非哈希明文值仅用于兼容登录，
不会被自动改写；离线迁移由 ``python -m app.migrate_passwords`` 显式执行。
"""

from __future__ import annotations

import hmac
from typing import Optional

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from argon2.low_level import Type

__all__ = [
    "PASSWORD_MIN_LENGTH",
    "is_argon2id_hash",
    "password_validation_error",
    "hash_password",
    "verify_password",
]

PASSWORD_MIN_LENGTH = 6
_ARGON2ID_PREFIX = "$argon2id$"

#: OWASP 推荐的常用参数；Argon2 参数会随 hash 字符串保存，后续调整不影响旧密码校验。
_PASSWORD_HASHER = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
    type=Type.ID,
)


def is_argon2id_hash(value: Optional[str]) -> bool:
    return isinstance(value, str) and value.startswith(_ARGON2ID_PREFIX)


def password_validation_error(password: Optional[str]) -> Optional[str]:
    """返回可直接放入批量失败明细的中文原因；合法时返回 ``None``。"""
    if not isinstance(password, str) or not password.strip():
        return "密码不能为空"
    if len(password) < PASSWORD_MIN_LENGTH:
        return f"密码至少 {PASSWORD_MIN_LENGTH} 位"
    return None


def hash_password(password: str) -> str:
    """校验并生成 Argon2id 哈希。调用方应在返回 400 前先展示具体校验原因。"""
    error = password_validation_error(password)
    if error is not None:
        raise ValueError(error)
    return _PASSWORD_HASHER.hash(password)


def verify_password(password: str, stored_value: Optional[str]) -> bool:
    """校验 Argon2id 密码；兼容历史明文值，但不对其做自动升级。

    Argon2 的 ``verify`` 会抛出 ``VerifyMismatchError``；损坏或未知哈希一律按
    校验失败处理，避免异常泄露到 API。
    """
    if not isinstance(stored_value, str) or stored_value == "":
        return False
    if is_argon2id_hash(stored_value):
        try:
            return bool(_PASSWORD_HASHER.verify(stored_value, password))
        except (VerifyMismatchError, VerificationError, InvalidHashError, ValueError):
            return False
    # 过渡兼容：历史版本写入的是明文。使用常量时间比较，禁止将比较结果写回。
    return hmac.compare_digest(password.encode("utf-8"), stored_value.encode("utf-8"))
