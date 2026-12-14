#!/usr/bin/env python3
"""正式环境灰度前的只读、离线配置预检。

本工具只读取命令行显式给出的环境文件，不读取宿主进程环境、仓库中的
``.env``/``.env.prod``，不访问网络，也不执行 shell 变量展开或任何外部命令。

退出码：0 表示没有致命错误；1 表示存在致命错误；2 表示命令参数错误。
静态预检通过只说明给定文本满足本版本已知契约，不代表 DNS、证书、真实
存储/SMTP、代理、卷权限、运行态或环境验收已经通过。
"""

from __future__ import annotations

import argparse
import ipaddress
import math
import os
import posixpath
import re
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, unquote, urlsplit


MAX_ENV_FILE_BYTES = 1024 * 1024
NGINX_REQUEST_LIMIT_MB = 600
NGINX_PROXY_TIMEOUT_SECONDS = 1800
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
_BOOL_VALUES = _TRUE_VALUES | _FALSE_VALUES
_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_EMAIL_RE = re.compile(
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\Z"
)
_BUCKET_RE = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]\Z")
_REGION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}\Z")
_PG_TLS_QUERY_KEYS = frozenset(
    {
        "sslmode",
        "sslrootcert",
        "sslcert",
        "sslkey",
        "sslcrl",
        "sslcrldir",
        "ssl_min_protocol_version",
        "ssl_max_protocol_version",
    }
)
_PG_IDENTITY_QUERY_KEYS = frozenset(
    {
        "host",
        "hostaddr",
        "port",
        "user",
        "password",
        "dbname",
        "database",
    }
)
_PG_INSECURE_SSL_MODES = frozenset({"disable", "allow", "prefer"})
_PG_TRUSTED_SSL_MODES = frozenset({"require", "verify-ca", "verify-full"})
_PG_TLS_VERSION_VALUES = frozenset({"TLSv1.2", "TLSv1.3"})
_PG_TLS_PATH_KEYS = frozenset({"sslrootcert", "sslcert", "sslkey", "sslcrl", "sslcrldir"})

_MODE_VALUES = frozenset({"single", "multi"})

# 仅由当前 docker-compose.prod.yml、docker-compose.multi.yml 及后端实际读取的
# 变量组成。未知名称只提示，不打印其值；必填变量缺失仍会失败。
_COMMON_KEYS = frozenset(
    {
        "APP_ENV",
        "FRONTEND_PORT",
        "CORS_ORIGINS",
        "AUTH_SECRET_KEY",
        "AUTH_LEGACY_JWT_COMPAT",
        "TELEMETRY_ENABLED",
        "TELEMETRY_LOG_REQUESTS",
        "TELEMETRY_EXPOSE_ENDPOINT",
        "TELEMETRY_LOOP_INTERVAL_SECONDS",
        "TELEMETRY_RESOURCE_CACHE_SECONDS",
        "ADMIN_ACCOUNT",
        "ADMIN_PASSWORD",
        "ADMIN_EMAIL",
        "ADMIN_NAME",
        "DATABASE_URL",
        "DATABASE_POOL_SIZE",
        "DATABASE_MAX_OVERFLOW",
        "DATABASE_POOL_RECYCLE_SECONDS",
        "STORAGE_BACKEND",
        "STORAGE_DIR",
        "SUBMISSION_MAX_FILES",
        "SUBMISSION_MAX_TOTAL_MB",
        "SUBMISSION_MAX_REQUEST_MB",
        "SUBMISSION_CHUNK_SIZE_MB",
        "SUBMISSION_COMMENT_MAX_CHARS",
        "SUBMISSION_RESUME_CHUNK_MB",
        "SUBMISSION_RESUME_MAX_CHUNKS",
        "SUBMISSION_RESUME_TTL_SECONDS",
        "STORAGE_TIMEOUT_SECONDS",
        "STORAGE_IO_CONCURRENCY",
        "TMPDIR",
        "UPLOAD_TEMP_DIR",
        "EXPORT_TEMP_DIR",
        "EXPORT_JOB_DIR",
        "EXPORT_MAX_MB",
        "EXPORT_TIMEOUT_SECONDS",
        "EXPORT_CHUNK_SIZE_MB",
        "EXPORT_JOB_RETENTION_HOURS",
        "EXPORT_JOB_LEASE_SECONDS",
        "EXPORT_JOB_MAX_ATTEMPTS",
        "EXPORT_JOB_DOWNLOAD_TOKEN_SECONDS",
        "EXPORT_JOB_DISK_RESERVE_MB",
        "EXPORT_JOB_INLINE_WORKER",
        "EXPORT_JOB_INLINE_CONCURRENCY",
        "MAINTENANCE_STATE_DIR",
        "MAINTENANCE_ORPHAN_RETENTION_SECONDS",
        "MAINTENANCE_TASK_MAX_ATTEMPTS",
        "MAINTENANCE_TASK_LEASE_SECONDS",
        "SMTP_HOST",
        "SMTP_PORT",
        "SMTP_USERNAME",
        "SMTP_PASSWORD",
        "SMTP_FROM",
        "SMTP_TLS",
        "SMTP_ALLOW_INVALID_CERTS",
        "SMTP_PROXY",
        "MINIO_ENDPOINT",
        "MINIO_REGION",
        "MINIO_ACCESS_KEY",
        "MINIO_SECRET_KEY",
        "MINIO_BUCKET",
        "MINIO_SECURE",
        "MINIO_NETWORK_TIMEOUT_SECONDS",
    }
)
_BUILD_KEYS = frozenset(
    {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
)
_MULTI_KEYS = frozenset(
    {
        "POSTGRES_DB",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "BACKEND_REPLICAS",
        "EXPORT_WORKER_CONCURRENCY",
        "EXPORT_WORKER_POLL_SECONDS",
        "BACKEND_IMAGE",
        "FRONTEND_IMAGE",
    }
)
_KNOWN_KEYS = _COMMON_KEYS | _BUILD_KEYS | _MULTI_KEYS

_PLACEHOLDER_EXACT = frozenset(
    {
        "",
        "change-me",
        "changeme",
        "secret",
        "password",
        "admin",
        "test",
        "todo",
        "dummy",
        "sample",
        "placeholder",
        "replace-me",
        "your-password",
        "your-secret",
        "your-access-key",
        "your-secret-key",
        "minioadmin",
        "dev-insecure-secret-change-me",
        "change-me-in-production",
    }
)
_PLACEHOLDER_FRAGMENTS = (
    "replace-with",
    "replace_me",
    "replace-me",
    "change-me",
    "insecure-secret",
    "placeholder",
    "your-server-ip",
    "your-domain",
    "your-password",
    "your-secret",
    "todo",
)


class EnvFileError(Exception):
    """环境文件结构错误；消息不得包含环境变量值。"""


@dataclass(frozen=True)
class EnvEntry:
    key: str
    value: str
    line: int
    quote: Literal["bare", "single", "double"]


@dataclass(frozen=True)
class Finding:
    code: str
    message: str


@dataclass
class Report:
    mode: str
    errors: list[Finding] = field(default_factory=list)
    warnings: list[Finding] = field(default_factory=list)
    manual: list[Finding] = field(default_factory=list)

    def error(self, code: str, message: str) -> None:
        self.errors.append(Finding(code, message))

    def warn(self, code: str, message: str) -> None:
        self.warnings.append(Finding(code, message))

    def need_human(self, code: str, message: str) -> None:
        self.manual.append(Finding(code, message))


def _parse_double_quoted(raw: str, line: int) -> tuple[str, int]:
    chars: list[str] = []
    index = 1
    while index < len(raw):
        char = raw[index]
        if char == '"':
            return "".join(chars), index + 1
        if char == "\\" and index + 1 < len(raw):
            escaped = raw[index + 1]
            mapping = {
                "n": "\n",
                "r": "\r",
                "t": "\t",
                '"': '"',
                "\\": "\\",
            }
            chars.append(mapping.get(escaped, "\\" + escaped))
            index += 2
            continue
        chars.append(char)
        index += 1
    raise EnvFileError(f"第 {line} 行双引号未闭合")


def _parse_single_quoted(raw: str, line: int) -> tuple[str, int]:
    end = raw.find("'", 1)
    if end < 0:
        raise EnvFileError(f"第 {line} 行单引号未闭合")
    return raw[1:end], end + 1


def _parse_value(raw: str, line: int) -> tuple[str, Literal["bare", "single", "double"]]:
    if not raw:
        return "", "bare"
    if raw[0] in {"'", '"'}:
        if raw[0] == "'":
            value, end = _parse_single_quoted(raw, line)
            quote: Literal["single", "double"] = "single"
        else:
            value, end = _parse_double_quoted(raw, line)
            quote = "double"
        suffix = raw[end:]
        if suffix:
            if not suffix[0].isspace():
                raise EnvFileError(f"第 {line} 行引号后存在歧义字符")
            remainder = suffix.strip()
            if remainder and not remainder.startswith("#"):
                raise EnvFileError(f"第 {line} 行引号后存在无法解释的内容")
        return value, quote

    comment_at: int | None = None
    for index, char in enumerate(raw):
        if char == "#" and (index == 0 or raw[index - 1].isspace()):
            comment_at = index
            break
    value = raw if comment_at is None else raw[:comment_at]
    return value.rstrip(), "bare"


def parse_env_text(text: str) -> dict[str, EnvEntry]:
    """解析单行 dotenv 子集；不展开 ``$``、反引号或任何 shell 语法。"""

    if "\x00" in text:
        raise EnvFileError("环境文件包含 NUL 字节")
    values: dict[str, EnvEntry] = {}
    folded: dict[str, str] = {}
    for line_number, source_line in enumerate(text.splitlines(), 1):
        stripped = source_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        equals = source_line.find("=")
        if equals < 0:
            raise EnvFileError(f"第 {line_number} 行不是 KEY=VALUE 形式")
        key = source_line[:equals].strip()
        if not _KEY_RE.fullmatch(key):
            raise EnvFileError(f"第 {line_number} 行变量名不合法")
        upper_key = key.upper()
        if key in values or upper_key in folded:
            raise EnvFileError(f"第 {line_number} 行变量 {key} 重复或大小写歧义")
        raw_value = source_line[equals + 1 :].lstrip(" \t")
        value, quote = _parse_value(raw_value, line_number)
        values[key] = EnvEntry(key=key, value=value, line=line_number, quote=quote)
        folded[upper_key] = key
    return values


def _read_env_file(
    path_text: str, report: Report
) -> tuple[dict[str, EnvEntry] | None, int | None]:
    path = Path(path_text)
    try:
        metadata = path.lstat()
    except OSError as exc:
        report.error("E_FILE", f"无法读取显式指定的环境文件（{exc.strerror or '系统错误'}）")
        return None, None
    if stat.S_ISLNK(metadata.st_mode):
        report.error("E_FILE_SYMLINK", "环境文件不得是符号链接")
        return None, None
    if not stat.S_ISREG(metadata.st_mode):
        report.error("E_FILE_TYPE", "显式路径必须是普通文件")
        return None, None

    mode = stat.S_IMODE(metadata.st_mode)
    if mode & 0o077:
        report.error("E_FILE_MODE", "环境文件权限过宽；要求组和其他用户均无任何权限（如 0600）")
    try:
        euid = os.geteuid()
    except AttributeError:  # pragma: no cover - Linux 生产路径始终存在
        euid = metadata.st_uid
    if metadata.st_uid != euid:
        report.need_human(
            "M_FILE_OWNER",
            "环境文件所有者与当前执行用户不同；请人工确认受控账号、目录 ACL 与 SELinux 标签。",
        )

    flags = os.O_RDONLY
    flags |= getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        report.error("E_FILE_OPEN", f"无法打开环境文件（{exc.strerror or '系统错误'}）")
        return None, mode
    try:
        with os.fdopen(descriptor, "rb") as handle:
            data = handle.read(MAX_ENV_FILE_BYTES + 1)
    except OSError as exc:
        report.error("E_FILE_READ", f"读取环境文件失败（{exc.strerror or '系统错误'}）")
        return None, mode
    if len(data) > MAX_ENV_FILE_BYTES:
        report.error("E_FILE_SIZE", "环境文件超过 1 MiB 上限")
        return None, mode
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        report.error("E_FILE_ENCODING", "环境文件不是有效 UTF-8")
        return None, mode
    try:
        return parse_env_text(text), mode
    except EnvFileError as exc:
        report.error("E_FILE_SYNTAX", str(exc))
        return None, mode


def _text(values: dict[str, EnvEntry], key: str) -> str | None:
    entry = values.get(key)
    return None if entry is None else entry.value


def _trimmed(values: dict[str, EnvEntry], key: str) -> str | None:
    value = _text(values, key)
    return None if value is None else value.strip()


def _effective_default(values: dict[str, EnvEntry], key: str, default: str) -> str:
    value = _trimmed(values, key)
    return default if value is None or value == "" else value


def _is_placeholder(value: str) -> bool:
    stripped = value.strip()
    lowered = stripped.lower()
    if lowered in _PLACEHOLDER_EXACT:
        return True
    if lowered.startswith("<") and lowered.endswith(">"):
        return True
    return any(fragment in lowered for fragment in _PLACEHOLDER_FRAGMENTS)


def _unresolved_reference(entry: EnvEntry | None) -> bool:
    if entry is None or entry.quote == "single":
        return False
    # ``$$`` is Compose's literal-dollar escape; this tool never performs the
    # substitution itself. Any remaining $VAR/${VAR} is reported, not expanded.
    probe = entry.value.replace("$$", "")
    if "$(" in probe or "`" in probe:
        return True
    if re.search(r"(?<!\$)\$(?:\{|[A-Za-z_])", probe):
        return True
    stripped = entry.value.strip()
    return stripped.startswith("<") and stripped.endswith(">")


def _require_nonempty(values: dict[str, EnvEntry], key: str, report: Report) -> str | None:
    entry = values.get(key)
    if entry is None or not entry.value.strip():
        report.error(f"E_REQUIRED_{key}", f"必填变量 {key} 未设置或为空")
        return None
    return entry.value


def _integer(
    values: dict[str, EnvEntry],
    key: str,
    default: int | None,
    *,
    minimum: int,
    maximum: int | None = None,
    report: Report,
) -> int | None:
    raw = _trimmed(values, key)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw, 10)
    except ValueError:
        report.error(f"E_INT_{key}", f"变量 {key} 必须是十进制整数")
        return None
    if value < minimum or (maximum is not None and value > maximum):
        if maximum is None:
            report.error(f"E_RANGE_{key}", f"变量 {key} 必须大于等于 {minimum}")
        else:
            report.error(
                f"E_RANGE_{key}",
                f"变量 {key} 必须在 {minimum} 到 {maximum} 之间",
            )
        return None
    return value


def _number(
    values: dict[str, EnvEntry],
    key: str,
    default: float | None,
    *,
    minimum: float,
    maximum: float | None = None,
    report: Report,
) -> float | None:
    raw = _trimmed(values, key)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        report.error(f"E_NUMBER_{key}", f"变量 {key} 必须是数字")
        return None
    if not math.isfinite(value) or value < minimum or (
        maximum is not None and value > maximum
    ):
        if maximum is None:
            report.error(f"E_RANGE_{key}", f"变量 {key} 必须大于等于 {minimum:g}")
        else:
            report.error(
                f"E_RANGE_{key}",
                f"变量 {key} 必须在 {minimum:g} 到 {maximum:g} 之间",
            )
        return None
    return value


def _boolean(
    values: dict[str, EnvEntry], key: str, default: bool, report: Report
) -> bool | None:
    raw = _trimmed(values, key)
    if raw is None or raw == "":
        return default
    lowered = raw.lower()
    if lowered not in _BOOL_VALUES:
        report.error(
            f"E_BOOL_{key}",
            f"变量 {key} 必须是 true/false、yes/no、on/off 或 1/0",
        )
        return None
    return lowered in _TRUE_VALUES


def _validate_secret_strength(
    key: str,
    value: str,
    report: Report,
    *,
    minimum_length: int,
    minimum_unique: int,
) -> None:
    stripped = value.strip()
    if len(value) < minimum_length:
        report.error(
            f"E_SECRET_LENGTH_{key}",
            f"变量 {key} 必须至少 {minimum_length} 个字符",
        )
        return
    if _is_placeholder(value):
        report.error(f"E_SECRET_PLACEHOLDER_{key}", f"变量 {key} 不得使用占位值")
        return
    if len(set(stripped)) < minimum_unique:
        report.error(
            f"E_SECRET_DIVERSITY_{key}",
            f"变量 {key} 的字符多样性不足，无法视为强随机值",
        )
        return
    for period in range(1, min(16, len(stripped) // 2) + 1):
        if len(stripped) % period == 0 and stripped == stripped[:period] * (
            len(stripped) // period
        ):
            report.error(
                f"E_SECRET_REPEAT_{key}",
                f"变量 {key} 是简单重复模式，不能视为强随机值",
            )
            return
    if key == "ADMIN_PASSWORD" and stripped.isdigit():
        report.error("E_SECRET_NUMERIC_ADMIN", "ADMIN_PASSWORD 不得为纯数字弱口令")


def _validate_independent_secrets(secrets: dict[str, str], report: Report) -> None:
    keys = sorted(secrets)
    for index, left in enumerate(keys):
        for right in keys[index + 1 :]:
            if secrets[left] == secrets[right]:
                report.error(
                    "E_SECRET_REUSE",
                    f"{left} 与 {right} 必须使用彼此独立的随机值",
                )


def _account_placeholder(value: str) -> bool:
    lowered = value.strip().lower()
    return (
        lowered in {"replace-me", "your-account", "your-user", "changeme", "todo", "dummy"}
        or lowered.startswith(("replace-", "your-", "<"))
        or "replace-with" in lowered
    )


def _valid_email(value: str) -> bool:
    if len(value) > 254 or value.count("@") != 1:
        return False
    if not _EMAIL_RE.fullmatch(value):
        return False
    local, domain = value.rsplit("@", 1)
    return len(local) <= 64 and not domain.startswith(".") and not domain.endswith(".")


def _email_placeholder(value: str) -> bool:
    lowered = value.strip().lower()
    return (
        lowered.endswith(".invalid")
        or lowered.endswith("@example.com")
        or lowered.endswith("@example.net")
        or lowered.endswith("@example.org")
        or "your-" in lowered
        or _is_placeholder(lowered)
    )


def _host_placeholder(host: str) -> bool:
    lowered = host.strip().lower().rstrip(".")
    try:
        address = ipaddress.ip_address(lowered)
    except ValueError:
        address = None
    return (
        not lowered
        or lowered == "localhost"
        or lowered.endswith(".invalid")
        or lowered.endswith(".example")
        or lowered == "example.com"
        or lowered in {"your-host", "smtp.example.com", "minio.example.com"}
        or lowered.startswith("your-")
        or bool(address and (address.is_loopback or address.is_unspecified))
    )


def _validate_hostname(host: str) -> bool:
    candidate = host.strip().rstrip(".")
    if not candidate or len(candidate) > 253:
        return False
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        pass
    if candidate.startswith("-") or candidate.endswith("-"):
        return False
    labels = candidate.split(".")
    return all(
        0 < len(label) <= 63
        and re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", label)
        for label in labels
    )


def _validate_cors(values: dict[str, EnvEntry], report: Report) -> None:
    raw = _require_nonempty(values, "CORS_ORIGINS", report)
    if raw is None:
        return
    origins = [item.strip() for item in raw.split(",")]
    if not origins or any(not item for item in origins):
        report.error("E_CORS_EMPTY_ITEM", "CORS_ORIGINS 含空来源或多余逗号")
        return
    seen: set[tuple[str, str, int | None]] = set()
    for origin in origins:
        if origin == "*":
            report.error("E_CORS_WILDCARD", "生产 CORS_ORIGINS 不允许通配符来源")
            continue
        parsed = urlsplit(origin)
        try:
            port = parsed.port
        except ValueError:
            report.error("E_CORS_PORT", "CORS_ORIGINS 中存在非法端口")
            continue
        if parsed.scheme.lower() != "https":
            report.error("E_CORS_HTTPS", "CORS_ORIGINS 的每个来源都必须使用 HTTPS")
        if not parsed.hostname:
            report.error("E_CORS_HOST", "CORS_ORIGINS 的每个来源都必须包含主机名")
            continue
        if parsed.username is not None or parsed.password is not None:
            report.error("E_CORS_USERINFO", "CORS_ORIGINS 来源不得包含用户信息")
        if parsed.path not in {"", "/"}:
            report.error("E_CORS_PATH", "CORS_ORIGINS 必须是 origin，不能带路径")
        elif parsed.path == "/":
            report.error("E_CORS_TRAILING_SLASH", "CORS_ORIGINS origin 末尾不能带斜杠")
        if parsed.query or parsed.fragment:
            report.error("E_CORS_QUERY", "CORS_ORIGINS 来源不得包含查询串或片段")
        if not _validate_hostname(parsed.hostname) or _host_placeholder(parsed.hostname):
            report.error("E_CORS_PLACEHOLDER", "CORS_ORIGINS 含非法或占位主机名")
        normalized_port = 443 if port is None else port
        key = (parsed.scheme.lower(), parsed.hostname.lower(), normalized_port)
        if key in seen:
            report.error("E_CORS_DUPLICATE", "CORS_ORIGINS 含重复来源")
        seen.add(key)


def _safe_container_path(value: str) -> str | None:
    candidate = value.strip()
    if not candidate.startswith("/") or "\\" in candidate or "\x00" in candidate:
        return None
    normalized = posixpath.normpath(candidate)
    if normalized != candidate or normalized == "/":
        return None
    return normalized


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _validate_single_paths(values: dict[str, EnvEntry], report: Report) -> None:
    storage_backend = _effective_default(values, "STORAGE_BACKEND", "local").lower()
    if storage_backend not in {"local", "minio"}:
        report.error("E_STORAGE_BACKEND", "STORAGE_BACKEND 仅支持 local 或 minio")
    if storage_backend == "local":
        storage_raw = _effective_default(values, "STORAGE_DIR", "/data/uploaded_files")
        storage = _safe_container_path(storage_raw)
        if storage is None:
            report.error("E_STORAGE_PATH", "STORAGE_DIR 必须是规范化的绝对容器路径，且不能为根目录")
        elif not _under(storage, "/data") or storage == "/data":
            report.error("E_STORAGE_VOLUME", "单机生产 STORAGE_DIR 必须是 /data 下的专用子目录")
        else:
            for key in (
                "TMPDIR",
                "UPLOAD_TEMP_DIR",
                "EXPORT_TEMP_DIR",
                "EXPORT_JOB_DIR",
                "MAINTENANCE_STATE_DIR",
            ):
                default = {
                    "TMPDIR": "/data/tmp",
                    "UPLOAD_TEMP_DIR": "/data/tmp/upload",
                    "EXPORT_TEMP_DIR": "/data/tmp/export",
                    "EXPORT_JOB_DIR": "/data/tmp/export/jobs",
                    "MAINTENANCE_STATE_DIR": "/data/tmp/maintenance",
                }[key]
                raw_path = _effective_default(values, key, default)
                path = _safe_container_path(raw_path)
                if path is None:
                    report.error(f"E_PATH_{key}", f"{key} 必须是规范化的绝对容器路径")
                    continue
                if not _under(path, "/data"):
                    report.error(f"E_VOLUME_{key}", f"{key} 必须位于持久化 /data 卷内")
                if _under(path, storage):
                    report.error(
                        f"E_PATH_OVERLAP_{key}",
                        f"{key} 不得位于本地附件目录 STORAGE_DIR 内",
                    )


def _validate_multi_paths(values: dict[str, EnvEntry], report: Report) -> None:
    storage_backend = _effective_default(values, "STORAGE_BACKEND", "local").lower()
    if storage_backend not in {"local", "minio"}:
        report.error("E_STORAGE_BACKEND", "STORAGE_BACKEND 仅支持 local 或 minio")
    inline = _boolean(values, "EXPORT_JOB_INLINE_WORKER", False, report)
    if inline is True:
        report.warn(
            "W_MULTI_INLINE_IGNORED",
            "multi Compose 固定 EXPORT_JOB_INLINE_WORKER=false；当前环境文件中的 true 不生效。",
        )
    # 这些路径在 multi Compose 是硬编码共享卷。若用户填入不同值，提示其不会生效。
    expected_paths = {
        "STORAGE_DIR": "/data/uploaded_files",
        "TMPDIR": "/data/tmp",
        "UPLOAD_TEMP_DIR": "/data/tmp/upload",
        "EXPORT_TEMP_DIR": "/data/tmp/export",
        "EXPORT_JOB_DIR": "/data/tmp/export/jobs",
        "MAINTENANCE_STATE_DIR": "/data/tmp/maintenance",
    }
    for key, expected in expected_paths.items():
        raw = _trimmed(values, key)
        if raw not in {None, "", expected}:
            report.warn(
                f"W_MULTI_FIXED_{key}",
                f"multi Compose 将 {key} 固定为共享卷路径；环境文件中的不同值不会生效。",
            )
    if _trimmed(values, "EXPORT_JOB_INLINE_CONCURRENCY") not in {None, "", "1"}:
        report.warn(
            "W_MULTI_INLINE_CONCURRENCY_IGNORED",
            "multi Compose 固定关闭 Web 内联导出，EXPORT_JOB_INLINE_CONCURRENCY 不会生效。",
        )


def _validate_pg_tls_query(query: str, report: Report) -> dict[str, str] | None:
    """Validate the narrow TLS-only query allowlist for external PostgreSQL.

    libpq/psycopg may legitimately use ``sslmode=verify-full`` and certificate
    paths. Identity and non-TLS connection overrides must stay in the URL
    authority/path, never in the query string. No query value is printed.
    """

    if not query:
        report.need_human(
            "M_PG_TLS_UNSPECIFIED",
            "外部 PostgreSQL 未声明 sslmode/证书验证参数；请人工核对 TLS 模式、CA、主机名校验和失败关闭行为。",
        )
        return {}
    if len(query) > 4096:
        report.error("E_PG_QUERY_SIZE", "DATABASE_URL 的 PostgreSQL TLS 查询参数过长")
        return None
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=False)
    except ValueError:
        report.error("E_PG_QUERY_PARSE", "DATABASE_URL 的 PostgreSQL TLS 查询参数无法解析")
        return None
    if not pairs:
        report.need_human(
            "M_PG_TLS_UNSPECIFIED",
            "外部 PostgreSQL 未声明 sslmode/证书验证参数；请人工核对 TLS 模式、CA、主机名校验和失败关闭行为。",
        )
        return {}

    values: dict[str, str] = {}
    valid = True
    for raw_name, value in pairs:
        name = raw_name.lower()
        if not raw_name or raw_name != name:
            report.error(
                "E_PG_QUERY_NAME",
                "DATABASE_URL 的 PostgreSQL TLS 参数名必须非空且使用小写",
            )
            valid = False
            continue
        if name in _PG_IDENTITY_QUERY_KEYS:
            report.error(
                "E_PG_QUERY_IDENTITY",
                "DATABASE_URL 查询串不得覆盖 host、user、password、database 或 port",
            )
            valid = False
            continue
        if name not in _PG_TLS_QUERY_KEYS:
            report.error(
                "E_PG_QUERY_UNSUPPORTED",
                "DATABASE_URL 查询串只允许受限的 PostgreSQL TLS 参数",
            )
            valid = False
            continue
        if name in values:
            report.error(
                "E_PG_QUERY_DUPLICATE",
                f"DATABASE_URL 查询串不得重复参数 {name}",
            )
            valid = False
            continue
        if not value.strip():
            report.error(
                f"E_PG_QUERY_EMPTY_{name}",
                f"DATABASE_URL 查询参数 {name} 不得为空",
            )
            valid = False
            continue
        values[name] = value

    sslmode = values.get("sslmode")
    if sslmode is not None:
        mode = sslmode.strip().lower()
        if mode in _PG_INSECURE_SSL_MODES:
            report.error(
                "E_PG_TLS_DOWNGRADE",
                "生产外部 PostgreSQL 不得使用 sslmode=disable、allow 或 prefer",
            )
            valid = False
        elif mode not in _PG_TRUSTED_SSL_MODES:
            report.error(
                "E_PG_TLS_MODE",
                "sslmode 只支持 require、verify-ca、verify-full",
            )
            valid = False
        elif mode == "require":
            report.need_human(
                "M_PG_TLS_NO_VERIFY",
                "外部 PostgreSQL 使用 sslmode=require；传输会加密但不校验证书，"
                "请人工确认不能升级到 verify-ca/verify-full 的依据。",
            )
        elif mode == "verify-ca":
            report.need_human(
                "M_PG_TLS_NO_HOSTNAME",
                "外部 PostgreSQL 使用 sslmode=verify-ca；会校验 CA 但不校验主机名，"
                "请人工核对是否应使用 verify-full。",
            )
        if mode in {"verify-ca", "verify-full"} and "sslrootcert" not in values:
            report.need_human(
                "M_PG_TLS_TRUST_STORE",
                "外部 PostgreSQL 已要求证书校验但未显式提供 sslrootcert；"
                "请人工确认容器内受信 CA 存储存在且不可被未受控修改。",
            )
    else:
        report.need_human(
            "M_PG_TLS_UNSPECIFIED",
            "外部 PostgreSQL 未声明 sslmode/证书验证参数；请人工核对 TLS 模式、CA、主机名校验和失败关闭行为。",
        )

    for key in sorted(_PG_TLS_PATH_KEYS & values.keys()):
        path = _safe_container_path(values[key])
        if path is None:
            report.error(
                f"E_PG_TLS_PATH_{key}",
                f"{key} 必须是规范化的容器内绝对路径，且不能为根目录",
            )
            valid = False

    minimum = values.get("ssl_min_protocol_version")
    maximum = values.get("ssl_max_protocol_version")
    for key, version in (
        ("ssl_min_protocol_version", minimum),
        ("ssl_max_protocol_version", maximum),
    ):
        if version is not None and version not in _PG_TLS_VERSION_VALUES:
            report.error(
                f"E_PG_TLS_VERSION_{key}",
                f"{key} 只允许 TLSv1.2 或 TLSv1.3",
            )
            valid = False
    if minimum == "TLSv1.3" and maximum == "TLSv1.2":
        report.error(
            "E_PG_TLS_VERSION_RANGE",
            "ssl_min_protocol_version 不得高于 ssl_max_protocol_version",
        )
        valid = False
    return values if valid else None


def _parse_database_url(
    raw: str,
    *,
    mode: str,
    report: Report,
    entry: EnvEntry | None = None,
) -> dict[str, str] | None:
    lowered = raw.strip().lower()
    if _is_placeholder(lowered):
        report.error("E_DB_PLACEHOLDER", "DATABASE_URL 仍是未替换占位值")
        return None
    if lowered.startswith("sqlite"):
        if mode == "multi":
            report.error("E_DB_MULTI_SQLITE", "multi 模式 DATABASE_URL 不得使用 SQLite")
            return None
        prefix = "sqlite+pysqlite:///"
        if not raw.startswith(prefix):
            report.error("E_DB_SQLITE_DRIVER", "SQLite 连接串必须使用 sqlite+pysqlite:/// 前缀")
            return None
        path_text = raw[len(prefix) :]
        if "?" in path_text or "#" in path_text or path_text in {"", ":memory:"}:
            report.error("E_DB_SQLITE_MEMORY", "生产 SQLite 必须使用 /data 下的持久化文件")
            return None
        path = _safe_container_path(path_text)
        if path is None or not _under(path, "/data") or path == "/data":
            report.error("E_DB_SQLITE_PATH", "生产 SQLite 数据库文件必须位于 /data 下的专用路径")
            return None
        return {"kind": "sqlite", "path": path}
    if lowered.startswith("postgresql://"):
        report.error(
            "E_DB_DRIVER",
            "PostgreSQL 连接串必须显式使用 postgresql+psycopg:// 协议",
        )
        return None
    if not lowered.startswith("postgresql+psycopg://"):
        report.error("E_DB_SCHEME", "DATABASE_URL 仅支持 sqlite+pysqlite:/// 或 postgresql+psycopg://")
        return None
    if re.search(r"%(?![0-9A-Fa-f]{2})", raw):
        report.error("E_DB_PERCENT", "DATABASE_URL 含不完整的百分号编码")
        return None
    if any(char.isspace() for char in raw):
        report.error("E_DB_WHITESPACE", "DATABASE_URL 不得含未编码空白字符")
        return None
    try:
        parsed = urlsplit(raw)
        port = parsed.port
        username = unquote(parsed.username) if parsed.username is not None else ""
        password = unquote(parsed.password) if parsed.password is not None else ""
    except (ValueError, UnicodeError):
        report.error("E_DB_PARSE", "DATABASE_URL 结构或百分号编码不合法")
        return None
    database = unquote(parsed.path[1:]) if parsed.path.startswith("/") else ""
    if not parsed.hostname or not _validate_hostname(parsed.hostname):
        report.error("E_DB_HOST", "DATABASE_URL 必须包含合法主机名")
        return None
    if parsed.hostname.lower() in {"example.com", "localhost"} or parsed.hostname.lower().endswith(
        (".invalid", ".example")
    ):
        report.error("E_DB_PLACEHOLDER", "DATABASE_URL 使用了占位主机名")
        return None
    if not username or not password or not database:
        report.error("E_DB_CREDENTIALS", "生产 PostgreSQL 连接串必须包含用户名、口令和数据库名")
        return None
    if "/" in database or parsed.fragment:
        report.error("E_DB_AMBIGUOUS", "DATABASE_URL 不得包含额外路径或片段")
        return None
    if parsed.query and mode == "multi":
        report.error(
            "E_DB_QUERY_MULTI",
            "multi 的内网 PostgreSQL DATABASE_URL 不接受查询参数",
        )
        return None
    tls_query = _validate_pg_tls_query(parsed.query, report) if mode == "single" else {}
    if tls_query is None:
        return None
    if mode == "multi":
        if parsed.hostname.lower() != "postgres" or port not in {None, 5432}:
            report.error("E_DB_MULTI_HOST", "multi 的 DATABASE_URL 必须指向 Compose 服务 postgres:5432")
    return {
        "kind": "postgresql",
        "host": parsed.hostname.lower(),
        "port": str(port or 5432),
        "user": username,
        "password": password,
        "database": database,
        "tls_query": tls_query,
    }


def _validate_database(
    values: dict[str, EnvEntry], mode: str, report: Report, secrets: dict[str, str]
) -> dict[str, str] | None:
    default = "sqlite+pysqlite:////data/homework.db" if mode == "single" else None
    raw = _trimmed(values, "DATABASE_URL")
    if raw is None or raw == "":
        if default is None:
            report.error("E_REQUIRED_DATABASE_URL", "multi 模式必须显式设置 DATABASE_URL")
            return None
        raw = default
    parsed = _parse_database_url(
        raw, mode=mode, report=report, entry=values.get("DATABASE_URL")
    )
    if parsed is None:
        return None
    if parsed["kind"] == "postgresql":
        _validate_secret_strength(
            "DATABASE_URL_PASSWORD",
            parsed["password"],
            report,
            minimum_length=12,
            minimum_unique=6,
        )
        if mode == "single":
            secrets["DATABASE_URL_PASSWORD"] = parsed["password"]
    if mode == "multi":
        postgres_db = _effective_default(values, "POSTGRES_DB", "homework")
        postgres_user = _effective_default(values, "POSTGRES_USER", "homework")
        postgres_password = _require_nonempty(values, "POSTGRES_PASSWORD", report)
        if postgres_password is not None:
            _validate_secret_strength(
                "POSTGRES_PASSWORD",
                postgres_password,
                report,
                minimum_length=16,
                minimum_unique=8,
            )
            secrets["POSTGRES_PASSWORD"] = postgres_password
        if parsed["kind"] == "postgresql":
            if parsed["user"] != postgres_user:
                report.error("E_DB_USER_MISMATCH", "DATABASE_URL 用户名必须与 POSTGRES_USER 完全一致")
            if parsed["database"] != postgres_db:
                report.error("E_DB_NAME_MISMATCH", "DATABASE_URL 数据库名必须与 POSTGRES_DB 完全一致")
            if postgres_password is not None and parsed["password"] != postgres_password:
                report.error(
                    "E_DB_PASSWORD_MISMATCH",
                    "DATABASE_URL 中解码后的口令必须与 POSTGRES_PASSWORD 完全一致",
                )
    return parsed


def _validate_storage(
    values: dict[str, EnvEntry], report: Report, secrets: dict[str, str]
) -> None:
    backend = _effective_default(values, "STORAGE_BACKEND", "local").lower()
    if backend != "minio":
        minio_name_present = any(
            _trimmed(values, key)
            for key in (
                "MINIO_ENDPOINT",
                "MINIO_ACCESS_KEY",
                "MINIO_SECRET_KEY",
                "MINIO_BUCKET",
            )
        )
        if minio_name_present:
            report.warn("W_MINIO_IGNORED", "STORAGE_BACKEND=local 时 MinIO 连接变量不会生效。")
        return

    endpoint = _require_nonempty(values, "MINIO_ENDPOINT", report)
    access_key = _require_nonempty(values, "MINIO_ACCESS_KEY", report)
    secret_key = _require_nonempty(values, "MINIO_SECRET_KEY", report)
    bucket = _require_nonempty(values, "MINIO_BUCKET", report)
    secure = _boolean(values, "MINIO_SECURE", False, report)
    _number(
        values,
        "MINIO_NETWORK_TIMEOUT_SECONDS",
        30.0,
        minimum=0.1,
        maximum=3600,
        report=report,
    )
    if endpoint is not None:
        try:
            parsed = urlsplit(endpoint)
            port = parsed.port
        except ValueError:
            report.error("E_MINIO_ENDPOINT_PARSE", "MINIO_ENDPOINT 结构或端口不合法")
        else:
            if parsed.scheme.lower() != "https":
                report.error("E_MINIO_HTTPS", "生产 MINIO_ENDPOINT 必须使用 https://")
            if not parsed.hostname or not _validate_hostname(parsed.hostname):
                report.error("E_MINIO_HOST", "MINIO_ENDPOINT 必须包含合法主机名")
            elif _host_placeholder(parsed.hostname):
                report.error("E_MINIO_PLACEHOLDER", "MINIO_ENDPOINT 使用了占位主机名")
            if parsed.username is not None or parsed.password is not None:
                report.error("E_MINIO_USERINFO", "MINIO_ENDPOINT 不得包含用户信息")
            if parsed.path not in {"", "/"} or parsed.query or parsed.fragment or port == 0:
                report.error("E_MINIO_AMBIGUOUS", "MINIO_ENDPOINT 不得包含路径、查询串或片段")
    if secure is not True:
        report.error("E_MINIO_SECURE", "生产 MinIO 必须显式设置 MINIO_SECURE=true")
    if access_key is not None:
        if access_key.strip().lower() in {"minioadmin", "admin", "accesskey"}:
            report.error("E_MINIO_ACCESS_PLACEHOLDER", "MINIO_ACCESS_KEY 不得使用默认占位值")
    if secret_key is not None:
        _validate_secret_strength(
            "MINIO_SECRET_KEY",
            secret_key,
            report,
            minimum_length=16,
            minimum_unique=8,
        )
        secrets["MINIO_SECRET_KEY"] = secret_key
    if bucket is not None and not _BUCKET_RE.fullmatch(bucket.strip().lower()):
        report.error("E_MINIO_BUCKET", "MINIO_BUCKET 必须是 3-63 位小写 DNS 风格名称")
    region = _trimmed(values, "MINIO_REGION")
    if region and not _REGION_RE.fullmatch(region):
        report.error("E_MINIO_REGION", "MINIO_REGION 格式不合法")
    report.need_human(
        "M_MINIO_TLS",
        "MinIO 的 TLS 证书链、对象前缀、桶策略、版本化和实际共享访问需在隔离环境人工验收。",
    )


def _validate_smtp(values: dict[str, EnvEntry], report: Report, secrets: dict[str, str]) -> None:
    host = _trimmed(values, "SMTP_HOST")
    username_raw = _text(values, "SMTP_USERNAME")
    password_raw = _text(values, "SMTP_PASSWORD")
    username = username_raw if username_raw and username_raw.strip() else None
    password = password_raw if password_raw and password_raw.strip() else None
    sender = _trimmed(values, "SMTP_FROM")
    proxy = _trimmed(values, "SMTP_PROXY")
    allow_invalid = _boolean(values, "SMTP_ALLOW_INVALID_CERTS", False, report)
    port = _integer(values, "SMTP_PORT", 465, minimum=1, maximum=65535, report=report)
    tls_mode = _effective_default(values, "SMTP_TLS", "auto").lower()

    if not host:
        if username or password or sender:
            report.error("E_SMTP_HOST", "配置了 SMTP 凭据或发件人时必须提供 SMTP_HOST")
        if proxy:
            report.error("E_SMTP_PROXY_HOST", "配置了 SMTP_PROXY 时必须同时提供 SMTP_HOST")
        report.need_human(
            "M_SMTP_DISABLED",
            "当前静态配置未启用 SMTP；请人工确认验证码和通知是否允许停用。",
        )
        return

    if _host_placeholder(host) or not _validate_hostname(host):
        report.error("E_SMTP_PLACEHOLDER", "SMTP_HOST 是非法或未替换的占位主机名")
    if tls_mode not in {"auto", "ssl", "starttls", "none"}:
        report.error("E_SMTP_TLS_MODE", "SMTP_TLS 仅支持 auto、ssl、starttls、none")
        tls_mode = ""
    if tls_mode == "none":
        report.error("E_SMTP_TLS_NONE", "生产 SMTP 不得显式关闭 TLS")
    if tls_mode == "auto" and port not in {465, 587}:
        report.error(
            "E_SMTP_AUTO_PLAIN",
            "SMTP_TLS=auto 在 465/587 以外端口会退化为明文；请显式选择 ssl/starttls 或正确端口",
        )
    if port == 465 and tls_mode == "starttls":
        report.warn("W_SMTP_PORT_TLS", "SMTP_PORT=465 与 starttls 组合不常见，请核对服务端协议")
    if port == 587 and tls_mode == "ssl":
        report.warn("W_SMTP_PORT_TLS", "SMTP_PORT=587 与隐式 ssl 组合不常见，请核对服务端协议")
    if allow_invalid is True:
        report.error("E_SMTP_INVALID_CERTS", "生产不得设置 SMTP_ALLOW_INVALID_CERTS=true")
    if not sender:
        report.error("E_SMTP_FROM", "启用 SMTP 时必须提供 SMTP_FROM")
    elif not _valid_email(sender) or _email_placeholder(sender):
        report.error("E_SMTP_FROM_INVALID", "SMTP_FROM 必须是合法的非占位邮箱地址")

    has_user = bool(username)
    has_password = bool(password)
    if has_user != has_password:
        report.error("E_SMTP_AUTH_PAIR", "SMTP_USERNAME 与 SMTP_PASSWORD 必须同时提供或同时留空")
    elif has_user and has_password:
        assert username is not None and password is not None
        if _is_placeholder(password):
            report.error("E_SMTP_PASSWORD_PLACEHOLDER", "SMTP_PASSWORD 不得使用占位值")
        _validate_secret_strength(
            "SMTP_PASSWORD",
            password,
            report,
            minimum_length=8,
            minimum_unique=4,
        )
        secrets["SMTP_PASSWORD"] = password
    else:
        report.need_human(
            "M_SMTP_NO_AUTH",
            "SMTP 当前按免认证方式配置；请人工确认目标服务器确实允许且仅允许受控来源使用。",
        )

    if proxy:
        try:
            parsed_proxy = urlsplit(proxy)
            proxy_port = parsed_proxy.port
        except ValueError:
            report.error("E_SMTP_PROXY_PARSE", "SMTP_PROXY 结构或端口不合法")
        else:
            if parsed_proxy.scheme.lower() not in {"http", "https"}:
                report.error("E_SMTP_PROXY_SCHEME", "SMTP_PROXY 仅支持 HTTP CONNECT 代理")
            if not parsed_proxy.hostname or not _validate_hostname(parsed_proxy.hostname):
                report.error("E_SMTP_PROXY_HOST_INVALID", "SMTP_PROXY 必须包含合法主机名")
            if parsed_proxy.username is not None or parsed_proxy.password is not None:
                report.error("E_SMTP_PROXY_USERINFO", "SMTP_PROXY 不得在 URL 中携带凭据")
            if (
                parsed_proxy.path not in {"", "/"}
                or parsed_proxy.query
                or parsed_proxy.fragment
                or proxy_port == 0
            ):
                report.error(
                    "E_SMTP_PROXY_AMBIGUOUS",
                    "SMTP_PROXY 不得包含路径、查询串或片段",
                )

    report.need_human(
        "M_SMTP_TLS",
        "SMTP 证书链、主机名、TLS 协商、认证方式和投递连通性必须在隔离测试环境人工验收。",
    )


def _validate_upload_and_export(values: dict[str, EnvEntry], report: Report) -> None:
    max_files = _integer(
        values,
        "SUBMISSION_MAX_FILES",
        10,
        minimum=1,
        maximum=1000,
        report=report,
    )
    total_mb = _integer(
        values, "SUBMISSION_MAX_TOTAL_MB", 550, minimum=1, maximum=1024 * 1024, report=report
    )
    request_mb = _integer(
        values, "SUBMISSION_MAX_REQUEST_MB", 600, minimum=1, maximum=1024 * 1024, report=report
    )
    chunk_mb = _integer(values, "SUBMISSION_CHUNK_SIZE_MB", 1, minimum=1, report=report)
    _integer(values, "SUBMISSION_COMMENT_MAX_CHARS", 5000, minimum=1, report=report)
    resume_chunk_mb = _integer(values, "SUBMISSION_RESUME_CHUNK_MB", 4, minimum=1, report=report)
    _integer(values, "SUBMISSION_RESUME_MAX_CHUNKS", 10000, minimum=1, report=report)
    _integer(values, "SUBMISSION_RESUME_TTL_SECONDS", 86400, minimum=1, report=report)
    _number(values, "STORAGE_TIMEOUT_SECONDS", 30.0, minimum=0.1, maximum=3600, report=report)
    _integer(values, "STORAGE_IO_CONCURRENCY", 4, minimum=1, maximum=128, report=report)

    if request_mb is not None and request_mb > NGINX_REQUEST_LIMIT_MB:
        report.error(
            "E_REQUEST_PROXY",
            f"SUBMISSION_MAX_REQUEST_MB 不得超过 Nginx 的 {NGINX_REQUEST_LIMIT_MB} MiB 请求边界",
        )
    if total_mb is not None and request_mb is not None:
        if total_mb > request_mb:
            report.error(
                "E_UPLOAD_TOTAL_REQUEST",
                "SUBMISSION_MAX_TOTAL_MB 不得大于 SUBMISSION_MAX_REQUEST_MB，否则业务配置不会生效",
            )
        elif max_files is not None and request_mb - total_mb < max(8, max_files):
            report.warn(
                "W_UPLOAD_HEADROOM",
                "SUBMISSION_MAX_REQUEST_MB 与 SUBMISSION_MAX_TOTAL_MB 余量偏小，multipart 开销可能导致 413。",
            )
    if chunk_mb is not None and total_mb is not None and chunk_mb > total_mb:
        report.error("E_UPLOAD_CHUNK", "SUBMISSION_CHUNK_SIZE_MB 不得大于整单上限")
    if resume_chunk_mb is not None and total_mb is not None and resume_chunk_mb > total_mb:
        report.error("E_RESUME_CHUNK", "SUBMISSION_RESUME_CHUNK_MB 不得大于整单上限")

    export_max = _integer(values, "EXPORT_MAX_MB", 1024, minimum=1, report=report)
    export_timeout = _number(
        values, "EXPORT_TIMEOUT_SECONDS", 1800.0, minimum=0.1, report=report
    )
    export_chunk = _integer(values, "EXPORT_CHUNK_SIZE_MB", 1, minimum=1, report=report)
    _integer(values, "EXPORT_JOB_RETENTION_HOURS", 72, minimum=1, report=report)
    lease_raw = _trimmed(values, "EXPORT_JOB_LEASE_SECONDS")
    lease: float | None = None
    if lease_raw:
        lease = _number(
            values, "EXPORT_JOB_LEASE_SECONDS", None, minimum=10.0, report=report
        )
    _integer(values, "EXPORT_JOB_MAX_ATTEMPTS", 3, minimum=1, maximum=20, report=report)
    _integer(
        values,
        "EXPORT_JOB_DOWNLOAD_TOKEN_SECONDS",
        120,
        minimum=15,
        maximum=3600,
        report=report,
    )
    reserve = _integer(values, "EXPORT_JOB_DISK_RESERVE_MB", 256, minimum=0, report=report)
    _integer(values, "EXPORT_JOB_INLINE_CONCURRENCY", 1, minimum=1, maximum=16, report=report)
    _integer(
        values,
        "MAINTENANCE_ORPHAN_RETENTION_SECONDS",
        86400,
        minimum=1,
        report=report,
    )
    _integer(values, "MAINTENANCE_TASK_MAX_ATTEMPTS", 8, minimum=1, maximum=20, report=report)
    _integer(values, "MAINTENANCE_TASK_LEASE_SECONDS", 300, minimum=10, report=report)

    if export_max is not None and export_chunk is not None and export_chunk > export_max:
        report.error("E_EXPORT_CHUNK", "EXPORT_CHUNK_SIZE_MB 不得大于 EXPORT_MAX_MB")
    if export_timeout is not None:
        effective_lease = lease if lease is not None else max(300.0, export_timeout + 120.0)
        if lease is not None and lease < export_timeout + 120.0:
            report.error(
                "E_EXPORT_LEASE",
                "EXPORT_JOB_LEASE_SECONDS 必须至少为 EXPORT_TIMEOUT_SECONDS + 120",
            )
        if effective_lease < export_timeout:
            report.error("E_EXPORT_LEASE_SHORT", "导出任务租约不得短于导出超时")
        if export_timeout > NGINX_PROXY_TIMEOUT_SECONDS:
            report.warn(
                "W_EXPORT_PROXY_TIMEOUT",
                f"EXPORT_TIMEOUT_SECONDS 超过 Nginx 当前 {NGINX_PROXY_TIMEOUT_SECONDS}s 代理超时，请核对下载链路。",
            )
    if reserve is not None and reserve < 64:
        report.warn("W_EXPORT_DISK_RESERVE", "EXPORT_JOB_DISK_RESERVE_MB 偏小，建议按卷容量重新评估。")


def _validate_common(values: dict[str, EnvEntry], mode: str, report: Report) -> dict[str, str]:
    secrets: dict[str, str] = {}
    app_env = _trimmed(values, "APP_ENV")
    if app_env is not None and app_env.lower() not in {"production", "prod"}:
        report.error(
            "E_APP_ENV_CONFLICT",
            "所选生产 Compose 固定 APP_ENV=production；环境文件中的非生产值会造成歧义",
        )
    _integer(
        values,
        "FRONTEND_PORT",
        80 if mode == "single" else 8880,
        minimum=1,
        maximum=65535,
        report=report,
    )
    _validate_cors(values, report)

    auth_secret = _require_nonempty(values, "AUTH_SECRET_KEY", report)
    if auth_secret is not None:
        _validate_secret_strength(
            "AUTH_SECRET_KEY",
            auth_secret,
            report,
            minimum_length=32,
            minimum_unique=10,
        )
        secrets["AUTH_SECRET_KEY"] = auth_secret

    legacy = _boolean(values, "AUTH_LEGACY_JWT_COMPAT", False, report)
    if legacy is True:
        report.warn(
            "W_LEGACY_JWT",
            "AUTH_LEGACY_JWT_COMPAT=true 会放宽旧 JWT 校验；只允许明确限时的迁移窗口。",
        )
        report.need_human(
            "M_LEGACY_JWT",
            "若启用 AUTH_LEGACY_JWT_COMPAT，请人工提供限时窗口、令牌失效计划和回退负责人。",
        )

    telemetry_enabled = _boolean(values, "TELEMETRY_ENABLED", True, report)
    telemetry_requests = _boolean(values, "TELEMETRY_LOG_REQUESTS", True, report)
    _boolean(values, "TELEMETRY_EXPOSE_ENDPOINT", True, report)
    if telemetry_enabled is False:
        report.error(
            "E_GRAY_OBSERVABILITY",
            "TELEMETRY_ENABLED=false 使当前灰度观察缺少应用遥测证据，无法放行。",
        )
    if telemetry_requests is False:
        report.error(
            "E_GRAY_OBSERVABILITY_REQUESTS",
            "TELEMETRY_LOG_REQUESTS=false 使当前灰度观察缺少请求证据，无法放行。",
        )
    _number(
        values,
        "TELEMETRY_LOOP_INTERVAL_SECONDS",
        0.5,
        minimum=0.05,
        maximum=60,
        report=report,
    )
    _number(
        values,
        "TELEMETRY_RESOURCE_CACHE_SECONDS",
        5.0,
        minimum=0.05,
        maximum=3600,
        report=report,
    )

    account = _require_nonempty(values, "ADMIN_ACCOUNT", report)
    if account is not None:
        if len(account) > 128 or any(char.isspace() for char in account):
            report.error("E_ADMIN_ACCOUNT", "ADMIN_ACCOUNT 必须非空、无空白且不超过 128 字符")
        elif _account_placeholder(account):
            report.error("E_ADMIN_ACCOUNT_PLACEHOLDER", "ADMIN_ACCOUNT 不得使用未替换占位值")
    admin_email = _require_nonempty(values, "ADMIN_EMAIL", report)
    if admin_email is not None and (
        not _valid_email(admin_email) or _email_placeholder(admin_email)
    ):
        report.error("E_ADMIN_EMAIL", "ADMIN_EMAIL 必须是合法的非占位邮箱地址")
    admin_password = _require_nonempty(values, "ADMIN_PASSWORD", report)
    if admin_password is not None:
        _validate_secret_strength(
            "ADMIN_PASSWORD",
            admin_password,
            report,
            minimum_length=16,
            minimum_unique=6,
        )
        if account is not None and admin_password == account:
            report.error("E_ADMIN_PASSWORD_ACCOUNT", "ADMIN_PASSWORD 不得与管理员账号相同")
        if admin_email is not None and admin_password.lower() == admin_email.lower():
            report.error("E_ADMIN_PASSWORD_EMAIL", "ADMIN_PASSWORD 不得与管理员邮箱相同")
        secrets["ADMIN_PASSWORD"] = admin_password

    pool_size = _integer(
        values,
        "DATABASE_POOL_SIZE",
        5,
        minimum=1,
        maximum=1000,
        report=report,
    )
    overflow = _integer(
        values,
        "DATABASE_MAX_OVERFLOW",
        10,
        minimum=0,
        maximum=10000,
        report=report,
    )
    _integer(
        values,
        "DATABASE_POOL_RECYCLE_SECONDS",
        1800,
        minimum=1,
        report=report,
    )

    if mode == "single":
        _validate_single_paths(values, report)
        inline = _boolean(values, "EXPORT_JOB_INLINE_WORKER", True, report)
        if inline is False:
            report.error(
                "E_SINGLE_INLINE_DISABLED",
                "单机生产 Compose 没有独立导出 worker；关闭内联执行会让导出永久排队",
            )
    else:
        _validate_multi_paths(values, report)

    _validate_upload_and_export(values, report)
    _validate_storage(values, report, secrets)
    _validate_smtp(values, report, secrets)
    database = _validate_database(values, mode, report, secrets)
    _validate_independent_secrets(secrets, report)

    if mode == "multi":
        replicas = _integer(
            values, "BACKEND_REPLICAS", 2, minimum=2, maximum=100, report=report
        )
        _integer(
            values,
            "EXPORT_WORKER_CONCURRENCY",
            2,
            minimum=1,
            maximum=64,
            report=report,
        )
        _number(
            values,
            "EXPORT_WORKER_POLL_SECONDS",
            5.0,
            minimum=0.1,
            maximum=300,
            report=report,
        )
        if replicas is not None and pool_size is not None and overflow is not None:
            worst_case = replicas * (pool_size + overflow) + (pool_size + overflow)
            if worst_case > 80:
                report.warn(
                    "W_PG_CONNECTION_BUDGET",
                    "按副本、worker 与连接池上限估算的 PostgreSQL 连接数偏高，请复核 max_connections。",
                )
        report.need_human(
            "M_PG_CAPACITY",
            "请人工核对 PostgreSQL max_connections、备份窗口、复制/高可用方案及连接池预算。",
        )
        report.need_human(
            "M_SHARED_VOLUME",
            "多实例的 uploaded_files/shared_tmp 必须由所有 Web 与 worker 共享，"
            "并支持可靠 flock 与 SQLite 写锁；需在隔离卷人工验收。",
        )
        if database is not None and database.get("kind") == "sqlite":
            report.error("E_DB_MULTI_SQLITE", "multi 必须使用同一个 PostgreSQL 数据库")

    report.need_human(
        "M_SECRET_PROVENANCE",
        "请人工确认所有密钥由 CSPRNG 生成、通过受管渠道分发，并制定了轮换与销毁流程；静态检查不能证明随机性。",
    )
    report.need_human(
        "M_CORS_ORIGIN",
        "请人工确认 CORS_ORIGINS 与浏览器实际 HTTPS origin 完全一致，且 TLS 在受信任入口终止。",
    )
    report.need_human(
        "M_PROXY_CHAIN",
        "请人工核对最外层 LB/CDN/WAF、Nginx 与应用的请求上限、超时、流式转发和 HTTPS 头设置。",
    )
    report.need_human(
        "M_DISK_CAPACITY",
        "请人工按上传暂存、导出成品保留期、单任务上限、保留空间、并发与重试核算卷容量和 inode。",
    )
    report.need_human(
        "M_DATA_PERMISSIONS",
        "请人工核对 /data、共享卷及宿主机挂载的属主/组/权限、ACL、SELinux 标签、可用空间和文件锁能力；本工具不访问数据目录。",
    )
    report.need_human(
        "M_RUNTIME_ACCEPTANCE",
        "离线预检不能替代 DNS、TLS 证书、代理/LB/WAF、SMTP、MinIO、卷权限、文件锁与运行态验收。",
    )
    return secrets


def _render(report: Report, mode: int | None) -> str:
    sections = [
        "正式环境灰度配置只读预检",
        f"模式：{report.mode}",
        "环境文件：显式指定（未读取宿主 dotenv/环境变量）",
        f"文件权限：{stat.S_IMODE(mode):04o}" if mode is not None else "文件权限：无法读取",
        "",
    ]
    if report.errors:
        sections.append("致命错误：")
        sections.extend(f"[错误] {item.code}：{item.message}" for item in report.errors)
        sections.append("")
    if report.warnings:
        sections.append("建议：")
        sections.extend(f"[建议] {item.code}：{item.message}" for item in report.warnings)
        sections.append("")
    if report.manual:
        sections.append("须人工提供的条件：")
        sections.extend(f"[人工] {item.code}：{item.message}" for item in report.manual)
        sections.append("")
    if report.errors:
        sections.append(
            f"结果：静态预检未通过，共 {len(report.errors)} 个致命错误；"
            "不得据此进入发布窗口。"
        )
    else:
        sections.append(
            f"结果：静态预检通过（{len(report.warnings)} 条建议，{len(report.manual)} 项人工条件）；"
            "不代表生产环境验收或发布批准。"
        )
    return "\n".join(sections)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 ops/release/preflight.py",
        description="只读、离线的正式环境配置预检；只读取显式 --env-file。",
    )
    parser.add_argument("--mode", required=True, choices=sorted(_MODE_VALUES))
    parser.add_argument("--env-file", required=True, dest="env_file")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    report = Report(mode=args.mode)
    entries, mode = _read_env_file(args.env_file, report)
    if entries is not None:
        for key in entries:
            if key not in _KNOWN_KEYS:
                report.warn(
                    f"W_UNKNOWN_{key}",
                    f"变量 {key} 未被当前两套生产 Compose 或后端实际读取；请检查拼写和生效范围。",
                )
        for key, entry in entries.items():
            if _unresolved_reference(entry):
                report.error(
                    f"E_EXPANSION_{key}",
                    f"变量 {key} 含未解析变量引用；本工具不读取宿主环境也不执行变量展开",
                )
        if args.mode == "single" and any(
            _trimmed(entries, key)
            for key in (_MULTI_KEYS | _BUILD_KEYS)
        ):
            report.warn(
                "W_SINGLE_MULTI_ONLY",
                "POSTGRES_*、BACKEND_REPLICAS、EXPORT_WORKER_*、镜像及构建代理变量仅对 multi Compose 生效。",
            )
        _validate_common(entries, args.mode, report)
    sys.stdout.write(_render(report, mode) + "\n")
    return 0 if not report.errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
