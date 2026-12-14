#!/usr/bin/env python3
"""Build, verify, and smoke-test an offline release candidate.

The builder copies only an explicit allowlist from the current working tree.  It
never copies dotenv files, data, caches, logs, hidden runtime state, or keys into
a Docker build context.  Verification is deliberately offline: it uses only the
package and the Python standard library, and never contacts Docker or a network.

Examples (run from the repository root, where ``ops/release/candidate.py`` lives):

    CANDIDATE_DIR="${CANDIDATE_DIR:?set the extracted candidate directory}"
    python3 ops/release/candidate.py build
    python3 ops/release/candidate.py verify --bundle "$CANDIDATE_DIR"
    python3 ops/release/candidate.py smoke --bundle "$CANDIDATE_DIR"
"""

from __future__ import annotations

import argparse
import fnmatch
import gzip
import hashlib
import io
import json
import os
import platform
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping, Sequence

SCHEMA_VERSION = 1
DEFAULT_BASE_COMMIT = "3389ef2"
ARCHIVE_NAME = "candidate-images.tar.gz"
COMMON_OVERLAY_NAME = "docker-compose.candidate.yml"
MULTI_OVERLAY_NAME = "docker-compose.candidate.multi.yml"
VERIFY_SCRIPT_NAME = "verify.sh"
PACKAGE_README_NAME = "README.md"
MANIFEST_NAME = "manifest.json"
CHECKSUMS_NAME = "SHA256SUMS"
PACKAGE_FILE_NAMES = (
    ARCHIVE_NAME,
    COMMON_OVERLAY_NAME,
    MULTI_OVERLAY_NAME,
    VERIFY_SCRIPT_NAME,
    PACKAGE_README_NAME,
    "candidate.py",
    "candidate.md",
)

# The allowlist is by image context.  Adding a new runtime source root is an
# explicit review event; a broad repository walk is intentionally not used.
SOURCE_ALLOWLIST: dict[str, tuple[str, ...]] = {
    "backend": (
        ".dockerignore",
        "Dockerfile",
        "README.md",
        "pyproject.toml",
        "uvicorn-logging.json",
        "app",
    ),
    "frontend": (
        ".dockerignore",
        "Dockerfile",
        "index.html",
        "nginx.conf",
        "package.json",
        "pnpm-lock.yaml",
        "pnpm-workspace.yaml",
        "postcss.config.mjs",
        "tsconfig.json",
        "vite.config.ts",
        "public",
        "src",
    ),
}

# These files are fingerprinted as release inputs but are never copied into a
# build context.  The two dotenv paths are public, version-controlled examples.
CONFIG_PATHS = (
    ".env.prod.example",
    "backend/.env.example",
    "backend/Dockerfile",
    "frontend/Dockerfile",
    "frontend/nginx.conf",
    "docker-compose.prod.yml",
    "docker-compose.multi.yml",
)

EXCLUDED_DIR_NAMES = {
    "__pycache__",
    ".pytest_cache",
    ".hypothesis",
    ".mypy_cache",
    ".ruff_cache",
    ".venv",
    "venv",
    "node_modules",
    "dist",
    "build",
    "coverage",
    ".vite",
    ".cache",
    "data",
    "logs",
    ".git",
}
EXCLUDED_FILE_PATTERNS = (
    ".env",
    ".env.*",
    "*.local",
    "*.log",
    "*.db",
    "*.db-*",
    "*.sqlite",
    "*.sqlite3",
    "*.pyc",
    "*.pyo",
    "*.pem",
    "*.key",
    "*.crt",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_ed25519*",
    ".DS_Store",
    "Thumbs.db",
    "desktop.ini",
)
HASH_RE = re.compile(r"^[0-9a-f]{64}$")
IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
VERSION_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
SAFE_COMPONENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class CandidateError(RuntimeError):
    """A release-candidate operation cannot safely continue."""


@dataclass(frozen=True)
class CopiedFile:
    path: str
    size: int
    sha256: str


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_private_file(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    except Exception:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        raise


def json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def normalize_relpath(value: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value or "\\" in value:
        raise CandidateError(f"unsafe path: {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise CandidateError(f"path traversal or non-canonical path rejected: {value!r}")
    if str(path) != value:
        raise CandidateError(f"non-canonical path rejected: {value!r}")
    return value


def is_sensitive_path(relative: str, *, allowed_dotfiles: set[str] | None = None) -> bool:
    allowed_dotfiles = allowed_dotfiles or set()
    parts = PurePosixPath(relative).parts
    basename = parts[-1]
    if any(part in EXCLUDED_DIR_NAMES for part in parts[:-1]):
        return True
    if any(part.startswith(".") for part in parts[:-1] if not (len(parts) == 1 and part in allowed_dotfiles)):
        return True
    if basename.startswith(".") and basename not in allowed_dotfiles:
        return True
    return any(fnmatch.fnmatchcase(basename.lower(), pattern.lower()) for pattern in EXCLUDED_FILE_PATTERNS)


def _allowed_walk_files(repo: Path, relative_root: str) -> Iterable[tuple[Path, str]]:
    normalized = normalize_relpath(relative_root)
    source = repo / normalized
    if not source.exists():
        raise CandidateError(f"required allowlisted path is missing: {normalized}")
    if source.is_symlink():
        raise CandidateError(f"symlink in build allowlist rejected: {normalized}")
    resolved_repo = repo.resolve()
    if not source.resolve().is_relative_to(resolved_repo):
        raise CandidateError(f"allowlisted path escapes repository: {normalized}")
    if source.is_file():
        yield source, normalized
        return
    if not source.is_dir():
        raise CandidateError(f"unsupported allowlisted file type: {normalized}")

    for root, dirnames, filenames in os.walk(source, topdown=True, followlinks=False):
        root_path = Path(root)
        for dirname in list(dirnames):
            candidate = root_path / dirname
            rel = candidate.relative_to(repo).as_posix()
            if candidate.is_symlink():
                raise CandidateError(f"symlink in build context rejected: {rel}")
            if dirname in EXCLUDED_DIR_NAMES or dirname.startswith("."):
                dirnames.remove(dirname)
        dirnames.sort()
        for filename in sorted(filenames):
            candidate = root_path / filename
            rel = candidate.relative_to(repo).as_posix()
            normalize_relpath(rel)
            if candidate.is_symlink():
                raise CandidateError(f"symlink in build context rejected: {rel}")
            if not candidate.is_file():
                raise CandidateError(f"non-regular file in build context rejected: {rel}")
            if is_sensitive_path(rel, allowed_dotfiles={".dockerignore"}):
                continue
            if not candidate.resolve().is_relative_to(resolved_repo):
                raise CandidateError(f"build context file escapes repository: {rel}")
            yield candidate, rel


def copy_allowlisted_context(
    repo: Path,
    destination: Path,
    allowlist: Sequence[str],
    *,
    source_prefix: str,
) -> list[CopiedFile]:
    """Copy one image context from a repo-relative allowlist without symlinks."""

    prefix = normalize_relpath(source_prefix)
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    copied: list[CopiedFile] = []
    seen: set[str] = set()
    for root_entry in allowlist:
        repo_relative_entry = normalize_relpath(f"{prefix}/{root_entry}")
        for source, repo_relative in _allowed_walk_files(repo, repo_relative_entry):
            if repo_relative == prefix or not repo_relative.startswith(prefix + "/"):
                raise CandidateError(f"allowlist entry is outside context {prefix}: {repo_relative}")
            relative = repo_relative[len(prefix) + 1 :]
            normalize_relpath(relative)
            if relative in seen:
                continue
            seen.add(relative)
            data = source.read_bytes()
            target = destination / relative
            write_private_file(target, data)
            copied.append(CopiedFile(relative, len(data), sha256_bytes(data)))
    if not copied:
        raise CandidateError("refusing to build from an empty allowlisted context")
    return sorted(copied, key=lambda item: item.path)


def tree_digest(files: Sequence[CopiedFile] | Sequence[Mapping[str, Any]], prefix: str = "") -> str:
    digest = hashlib.sha256()
    for item in sorted(files, key=lambda value: value["path"] if isinstance(value, Mapping) else value.path):
        path = item["path"] if isinstance(item, Mapping) else item.path
        value = item["sha256"] if isinstance(item, Mapping) else item.sha256
        digest.update(f"{prefix}{path}\t{value}\n".encode("utf-8"))
    return digest.hexdigest()


def fingerprint_configs(repo: Path) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for relative in CONFIG_PATHS:
        normalize_relpath(relative)
        path = repo / relative
        if path.is_symlink() or not path.is_file():
            raise CandidateError(f"required public configuration input missing or unsafe: {relative}")
        data = path.read_bytes()
        result[relative] = {"sha256": sha256_bytes(data), "size": len(data)}
    return result


def git_output(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        env=_minimal_env(),
    )
    if result.returncode != 0:
        raise CandidateError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def verify_base_revision(repo: Path, requested_base: str) -> str:
    head = git_output(repo, "rev-parse", "HEAD")
    full_base = git_output(repo, "rev-parse", f"{requested_base}^{{commit}}")
    if head != full_base:
        raise CandidateError(
            f"working tree HEAD {head} is not the required base {requested_base} ({full_base})"
        )
    return head


def _minimal_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/var/tmp"),
        "DOCKER_CONFIG": os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker")),
        "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", "/var/tmp"),
        "COMPOSE_DISABLE_ENV_FILE": "1",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }
    if extra:
        env.update(extra)
    return env


def run_command(
    command: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    capture: bool = True,
) -> subprocess.CompletedProcess[str]:
    display = " ".join(command)
    print(f"+ {display}", file=sys.stderr, flush=True)
    try:
        return subprocess.run(
            list(command),
            cwd=cwd,
            env=dict(env) if env is not None else None,
            text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            check=False,
        )
    except FileNotFoundError as exc:
        raise CandidateError(f"required executable not found: {command[0]}") from exc


def checked_command(
    command: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    result = run_command(command, cwd=cwd, env=env, capture=True)
    if result.returncode != 0:
        output = (result.stdout or "") + (result.stderr or "")
        tail = "\n".join(output.strip().splitlines()[-30:])
        raise CandidateError(f"command failed ({result.returncode}): {' '.join(command)}\n{tail}")
    return result.stdout or ""


def docker_inspect(image_tag: str) -> dict[str, Any]:
    raw = checked_command(["docker", "image", "inspect", image_tag])
    try:
        values = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CandidateError("docker image inspect returned invalid JSON") from exc
    if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], dict):
        raise CandidateError("docker image inspect returned an unexpected shape")
    return values[0]


def effective_backend_dockerfile(source: Path, pip_index_url: str) -> tuple[bytes, dict[str, Any]]:
    """Inject only a pip index while preserving the declared dependency set."""

    parsed = urllib.parse.urlsplit(pip_index_url)
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or any(character in pip_index_url for character in "'\"\n\r\x00")
    ):
        raise CandidateError("--pip-index-url must be a credential-free HTTPS URL")
    original = source.read_bytes()
    try:
        text = original.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CandidateError("backend Dockerfile is not UTF-8") from exc
    pattern = re.compile(r"(?m)^(\s*RUN\s+)(?=HTTP_PROXY=)")
    effective, count = pattern.subn(
        lambda match: match.group(1) + f'export PIP_INDEX_URL="{pip_index_url}"; ', text
    )
    if count != 1 or "pip install" not in effective:
        raise CandidateError("backend Dockerfile layout no longer supports safe pip-index adaptation")
    effective_bytes = effective.encode("utf-8")
    return effective_bytes, {
        "kind": "build-time exported PIP_INDEX_URL environment",
        "original_path": "backend/Dockerfile",
        "original_sha256": sha256_bytes(original),
        "effective_sha256": sha256_bytes(effective_bytes),
        "pip_index_url": pip_index_url,
        "dependency_set_changed": False,
        "runtime_environment_changed": False,
    }


def build_image(
    *,
    context: Path,
    dockerfile: Path,
    tag: str,
    candidate_version: str,
    base_commit: str,
    source_digest: str,
) -> tuple[dict[str, Any], list[str]]:
    command = [
        "docker",
        "build",
        "--pull=false",
        "--progress=plain",
        # Docker bridge egress is blocked in some controlled build hosts.  The
        # allowlisted Dockerfiles only install public dependencies; using host
        # networking here avoids silently bypassing the host network policy.  It
        # does not publish ports or connect to application services.
        "--network=host",
        "--platform",
        "linux/amd64",
        "--label",
        f"org.opencontainers.image.revision={base_commit}",
        "--label",
        "org.opencontainers.image.title=file-upload-system",
        "--label",
        f"com.file-upload-system.candidate.version={candidate_version}",
        "--label",
        f"com.file-upload-system.candidate.source-sha256={source_digest}",
        "--tag",
        tag,
        "--file",
        str(dockerfile),
        str(context),
    ]
    print(f"Building {tag} ...", flush=True)
    checked_command(command)
    return docker_inspect(tag), command


def gzip_bytes(source: Path, destination: Path) -> None:
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as raw_out, gzip.GzipFile(
            filename="", mode="wb", fileobj=raw_out, compresslevel=6, mtime=0
        ) as gz_out, source.open("rb") as source_handle:
            shutil.copyfileobj(source_handle, gz_out, length=1024 * 1024)
    except Exception:
        try:
            destination.unlink()
        except FileNotFoundError:
            pass
        raise


def inspect_image_summary(info: dict[str, Any], role: str) -> dict[str, Any]:
    image_id = str(info.get("Id", ""))
    if not IMAGE_ID_RE.fullmatch(image_id):
        raise CandidateError(f"{role}: docker image ID is not immutable sha256 form")
    tags = info.get("RepoTags") or []
    config = info.get("Config") or {}
    labels = config.get("Labels") or {}
    size = info.get("Size")
    if not isinstance(size, int) or size < 0:
        raise CandidateError(f"{role}: docker image size missing")
    return {
        "role": role,
        "tag": tags[0] if len(tags) == 1 else None,
        "image_id": image_id,
        "repo_tags": tags,
        "repo_digests": info.get("RepoDigests") or [],
        "architecture": info.get("Architecture"),
        "os": info.get("Os"),
        "size_bytes": size,
        "labels": labels,
    }


def reserve_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_get(url: str, timeout: float = 4.0) -> tuple[int, dict[str, str], bytes]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, method="GET", headers={"User-Agent": "release-candidate-smoke"})
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, {key.lower(): value for key, value in response.headers.items()}, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {key.lower(): value for key, value in exc.headers.items()}, exc.read()


def _wait_for_http(url: str, timeout_seconds: int = 60) -> tuple[int, dict[str, str], bytes]:
    deadline = time.monotonic() + timeout_seconds
    last_error = "no response"
    while time.monotonic() < deadline:
        try:
            status, headers, body = _http_get(url)
            if status == 200:
                return status, headers, body
            last_error = f"HTTP {status}"
        except (OSError, urllib.error.URLError) as exc:
            last_error = str(exc)
        time.sleep(1)
    raise CandidateError(f"timed out waiting for {url}: {last_error}")


def docker_logs_tail(container: str, lines: int = 40) -> str:
    result = run_command(["docker", "logs", "--tail", str(lines), container], capture=True)
    output = ((result.stdout or "") + (result.stderr or "")).strip()
    return "\n".join(output.splitlines()[-lines:])


def run_smoke(backend_tag: str, frontend_tag: str, backend_id: str, frontend_id: str) -> dict[str, Any]:
    """Start only newly named containers on a private network and loopback port."""

    suffix = secrets.token_hex(6)
    backend_name = f"candidate-smoke-backend-{suffix}"
    frontend_name = f"candidate-smoke-frontend-{suffix}"
    network_name = f"candidate-smoke-net-{suffix}"
    port = reserve_loopback_port()
    created_network = False
    created_backend = False
    created_frontend = False
    env_dir: Path | None = None
    try:
        checked_command(["docker", "network", "create", "--label", "file-upload-system.candidate-smoke=true", network_name])
        created_network = True

        env_dir = Path(tempfile.mkdtemp(prefix="candidate-smoke-env-", dir="/var/tmp"))
        os.chmod(env_dir, 0o700)
        env_file = env_dir / "backend.env"
        env_values = {
            "APP_ENV": "production",
            "DATABASE_URL": "sqlite+pysqlite:////data/smoke.db",
            "DATABASE_POOL_SIZE": "1",
            "DATABASE_MAX_OVERFLOW": "0",
            "STORAGE_BACKEND": "local",
            "STORAGE_DIR": "/data/uploaded_files",
            "CORS_ORIGINS": f"http://127.0.0.1:{port}",
            "AUTH_SECRET_KEY": secrets.token_hex(32),
            "AUTH_LEGACY_JWT_COMPAT": "false",
            "TELEMETRY_ENABLED": "true",
            "TELEMETRY_LOG_REQUESTS": "true",
            "TELEMETRY_EXPOSE_ENDPOINT": "true",
            "TMPDIR": "/data/tmp",
            "UPLOAD_TEMP_DIR": "/data/tmp/upload",
            "EXPORT_TEMP_DIR": "/data/tmp/export",
            "EXPORT_JOB_DIR": "/data/tmp/export/jobs",
            "MAINTENANCE_STATE_DIR": "/data/tmp/maintenance",
            "EXPORT_JOB_INLINE_WORKER": "true",
            "SMTP_HOST": "",
            "SMTP_PORT": "465",
            "SMTP_USERNAME": "",
            "SMTP_PASSWORD": "",
            "SMTP_FROM": "",
            "SMTP_TLS": "auto",
            "SMTP_ALLOW_INVALID_CERTS": "false",
            "SMTP_PROXY": "",
            "MINIO_ENDPOINT": "",
            "MINIO_REGION": "",
            "MINIO_ACCESS_KEY": "",
            "MINIO_SECRET_KEY": "",
            "MINIO_BUCKET": "",
            "MINIO_SECURE": "false",
        }
        env_file.write_text("".join(f"{key}={value}\n" for key, value in env_values.items()), encoding="utf-8")
        os.chmod(env_file, 0o600)

        backend_command = [
            "docker", "run", "--detach", "--pull=never",
            "--name", backend_name,
            "--label", "file-upload-system.candidate-smoke=true",
            "--network", network_name,
            "--network-alias", "backend",
            "--tmpfs", "/data:rw,size=64m",
            "--env-file", str(env_file),
            backend_id,
        ]
        checked_command(backend_command)
        created_backend = True
        deadline = time.monotonic() + 60
        backend_ready = False
        while time.monotonic() < deadline:
            probe = run_command(
                [
                    "docker", "exec", backend_name, "python", "-c",
                    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).read()",
                ],
                capture=True,
            )
            if probe.returncode == 0:
                backend_ready = True
                break
            time.sleep(1)
        if not backend_ready:
            raise CandidateError("backend container did not become healthy\n" + docker_logs_tail(backend_name))

        frontend_command = [
            "docker", "run", "--detach", "--pull=never",
            "--name", frontend_name,
            "--label", "file-upload-system.candidate-smoke=true",
            "--network", network_name,
            "--publish", f"127.0.0.1:{port}:80",
            frontend_id,
        ]
        checked_command(frontend_command)
        created_frontend = True

        base_url = f"http://127.0.0.1:{port}"
        index_status, index_headers, index_body = _wait_for_http(base_url + "/", 60)
        text = index_body.decode("utf-8", errors="replace")
        if "作业提交系统" not in text or '<div id="root"' not in text:
            raise CandidateError("frontend index smoke assertion failed")
        cache_control = index_headers.get("cache-control", "")
        if "no-cache" not in cache_control:
            raise CandidateError(f"frontend index cache policy unexpected: {cache_control!r}")

        asset_paths = sorted(set(re.findall(r'(?:src|href)="(/assets/[^"?#]+)', text)))
        if not asset_paths:
            raise CandidateError("frontend index does not reference hashed assets")
        assets: list[dict[str, Any]] = []
        for asset_path in asset_paths:
            status, headers, body = _http_get(base_url + asset_path)
            if status != 200 or not body:
                raise CandidateError(f"frontend asset failed: {asset_path} -> HTTP {status}")
            if "immutable" not in headers.get("cache-control", ""):
                raise CandidateError(f"hashed asset cache policy unexpected: {asset_path}")
            assets.append(
                {
                    "path": asset_path,
                    "status": status,
                    "bytes": len(body),
                    "sha256": sha256_bytes(body),
                    "cache_control": headers.get("cache-control", ""),
                }
            )

        missing_status, missing_headers, _ = _http_get(base_url + "/assets/__candidate_missing__.js")
        if missing_status != 404 or "no-store" not in missing_headers.get("cache-control", ""):
            raise CandidateError(
                f"missing asset did not fail closed: HTTP {missing_status}, cache={missing_headers.get('cache-control')!r}"
            )

        api_status, api_headers, api_body = _http_get(base_url + "/api/health")
        if api_status != 200:
            raise CandidateError(f"/api/health failed: HTTP {api_status}")
        try:
            api_json = json.loads(api_body)
        except json.JSONDecodeError as exc:
            raise CandidateError("/api/health did not return JSON") from exc
        if api_json.get("status") != "ok":
            raise CandidateError(f"/api/health response unexpected: {api_json!r}")

        return {
            "status": "passed",
            "mode": "isolated-docker-network-loopback",
            "backend_tag": backend_tag,
            "backend_image_id": backend_id,
            "frontend_tag": frontend_tag,
            "frontend_image_id": frontend_id,
            "frontend_url": base_url,
            "index": {
                "status": index_status,
                "bytes": len(index_body),
                "sha256": sha256_bytes(index_body),
                "cache_control": cache_control,
            },
            "assets": assets,
            "missing_asset": {
                "status": missing_status,
                "cache_control": missing_headers.get("cache-control", ""),
            },
            "api_health": {
                "status": api_status,
                "bytes": len(api_body),
                "body_sha256": sha256_bytes(api_body),
                "upstream_status": api_headers.get("x-request-id") is not None,
            },
            "cleanup": "owned containers and network removed in finally block",
        }
    finally:
        if created_frontend:
            run_command(["docker", "rm", "-f", frontend_name], capture=True)
        if created_backend:
            run_command(["docker", "rm", "-f", backend_name], capture=True)
        if created_network:
            run_command(["docker", "network", "rm", network_name], capture=True)
        if env_dir is not None:
            shutil.rmtree(env_dir, ignore_errors=True)


def _compose_config(
    repo: Path,
    work_dir: Path,
    files: Sequence[Path],
    *,
    project_name: str,
    environment: Mapping[str, str],
    profiles: Sequence[str] = (),
) -> dict[str, Any]:
    """Render Compose twice: silent credential-safe check, then captured JSON."""

    env_file = work_dir / f"compose-{secrets.token_hex(5)}.env"
    write_private_file(
        env_file,
        "".join(f"{key}={value}\n" for key, value in sorted(environment.items())).encode("utf-8"),
    )
    base = [
        "docker", "compose", "--env-file", str(env_file),
        "--project-name", project_name,
    ]
    for compose_file in files:
        base.extend(("--file", str(compose_file)))
    for profile in profiles:
        base.extend(("--profile", profile))
    clean_env = _minimal_env()
    try:
        quiet_result = run_command(
            [*base, "config", "--quiet"], cwd=work_dir, env=clean_env, capture=True
        )
        if quiet_result.returncode != 0:
            raise CandidateError(f"compose quiet config failed: {quiet_result.stderr.strip()}")
        result = run_command(
            [*base, "config", "--format", "json"],
            cwd=work_dir,
            env=clean_env,
            capture=True,
        )
        if result.returncode != 0:
            # Never persist or echo the expanded Compose configuration.
            raise CandidateError(f"compose JSON config failed: {result.stderr.strip()}")
        try:
            value = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise CandidateError("compose config returned invalid JSON") from exc
        if not isinstance(value, dict):
            raise CandidateError("compose config returned an unexpected shape")
        return value
    finally:
        try:
            env_file.unlink()
        except FileNotFoundError:
            pass


def _persistent_volume_contract(
    repo: Path,
    prod: Mapping[str, Any],
    multi: Mapping[str, Any],
    project_name: str,
) -> dict[str, Any]:
    prod_services = prod.get("services") or {}
    multi_services = multi.get("services") or {}
    prod_volumes = prod_services.get("backend", {}).get("volumes") or []
    expected_bind = str((repo / "data" / "backend").resolve())
    bind_matches = [
        volume
        for volume in prod_volumes
        if volume.get("type") == "bind"
        and volume.get("source") == expected_bind
        and volume.get("target") == "/data"
    ]
    if len(bind_matches) != 1:
        raise CandidateError("prod backend persistent bind path changed or is ambiguous")

    top_volumes = multi.get("volumes") or {}
    expected_named = {
        "postgres_data": f"{project_name}_postgres_data",
        "uploaded_files": f"{project_name}_uploaded_files",
        "shared_tmp": f"{project_name}_shared_tmp",
    }
    actual_named = {
        key: (top_volumes.get(key) or {}).get("name")
        for key in expected_named
    }
    if actual_named != expected_named:
        raise CandidateError(f"multi project-scoped volume names changed: {actual_named!r}")

    expected_targets = {
        "backend": {"/data/uploaded_files": "uploaded_files", "/data/tmp": "shared_tmp"},
        "export-worker": {"/data/uploaded_files": "uploaded_files", "/data/tmp": "shared_tmp"},
        "postgres": {"/var/lib/postgresql/data": "postgres_data"},
    }
    for service_name, targets in expected_targets.items():
        volumes = multi_services.get(service_name, {}).get("volumes") or []
        for target, logical_name in targets.items():
            matches = [
                volume
                for volume in volumes
                if volume.get("type") == "volume"
                and volume.get("source") == logical_name
                and volume.get("target") == target
            ]
            if len(matches) != 1:
                raise CandidateError(
                    f"multi persistent volume contract changed for {service_name}:{target}"
                )

    return {
        "prod_bind": {
            "service": "backend",
            "source": expected_bind,
            "target": "/data",
            "created_or_read_by_check": False,
        },
        "multi_named": expected_named,
        "project_scoped": True,
        "created_or_read_by_check": False,
    }


def validate_compose_overlays(
    repo: Path,
    work_dir: Path,
    backend_tag: str,
    frontend_tag: str,
    common_overlay: Path,
    multi_overlay: Path,
    *,
    project_name: str | None = None,
) -> dict[str, Any]:
    synthetic_port = reserve_loopback_port()
    db_password = secrets.token_hex(16)
    project_name = project_name or f"candidate-config-{secrets.token_hex(4)}"
    environment = {
        "AUTH_SECRET_KEY": secrets.token_hex(32),
        "AUTH_LEGACY_JWT_COMPAT": "false",
        "ADMIN_ACCOUNT": "candidate-admin",
        "ADMIN_PASSWORD": secrets.token_hex(16),
        "ADMIN_EMAIL": "candidate@example.invalid",
        "ADMIN_NAME": "Candidate Validation",
        "CORS_ORIGINS": f"http://127.0.0.1:{synthetic_port}",
        "DATABASE_URL": f"postgresql+psycopg://candidate:{db_password}@postgres:5432/candidate",
        "POSTGRES_DB": "candidate",
        "POSTGRES_USER": "candidate",
        "POSTGRES_PASSWORD": db_password,
        "FRONTEND_PORT": str(synthetic_port),
        "BACKEND_REPLICAS": "1",
        "BACKEND_IMAGE": backend_tag,
        "FRONTEND_IMAGE": frontend_tag,
    }
    profiles = ("bootstrap", "migrate", "ops")
    prod = _compose_config(
        repo,
        work_dir,
        [repo / "docker-compose.prod.yml", common_overlay],
        project_name=project_name,
        environment=environment,
    )
    multi = _compose_config(
        repo,
        work_dir,
        [repo / "docker-compose.multi.yml", common_overlay, multi_overlay],
        project_name=project_name,
        environment=environment,
        profiles=profiles,
    )

    prod_services = prod.get("services") or {}
    multi_services = multi.get("services") or {}
    expected_prod = {"backend", "frontend"}
    expected_multi = {"postgres", "init", "migrate", "backend", "export-worker", "frontend", "ops"}
    if set(prod_services) != expected_prod:
        raise CandidateError(f"prod overlay service set changed: {sorted(prod_services)}")
    if set(multi_services) != expected_multi:
        raise CandidateError(f"multi overlay service set changed: {sorted(multi_services)}")
    if prod.get("name") != project_name or multi.get("name") != project_name:
        raise CandidateError("prod and multi configs did not use the same Compose project")

    backend_services = ("backend", "init", "migrate", "export-worker", "ops")
    for name in backend_services:
        if multi_services[name].get("image") != backend_tag:
            raise CandidateError(f"multi service {name} is not pinned to candidate backend")
        if multi_services[name].get("pull_policy") != "never":
            raise CandidateError(f"multi service {name} does not disable pulls")
    if multi_services["frontend"].get("image") != frontend_tag:
        raise CandidateError("multi frontend is not pinned to candidate frontend")
    if multi_services["frontend"].get("pull_policy") != "never":
        raise CandidateError("multi frontend does not disable pulls")
    if multi_services["postgres"].get("image") != "postgres:16-alpine":
        raise CandidateError("postgres dependency is not the expected pinned tag")
    if multi_services["postgres"].get("pull_policy") != "never":
        raise CandidateError("postgres must require an explicitly preloaded image")

    if prod_services["backend"].get("image") != backend_tag:
        raise CandidateError("prod backend is not pinned to candidate backend")
    if prod_services["frontend"].get("image") != frontend_tag:
        raise CandidateError("prod frontend is not pinned to candidate frontend")
    for name in expected_prod:
        if prod_services[name].get("pull_policy") != "never":
            raise CandidateError(f"prod service {name} does not disable pulls")

    for config in (prod, multi):
        for name, service in config["services"].items():
            image = service.get("image", "")
            if image.endswith(":latest") or image.endswith(":local"):
                raise CandidateError(f"service {name} uses forbidden image reference {image!r}")
            if name != "postgres" and image not in {backend_tag, frontend_tag}:
                raise CandidateError(f"service {name} uses another existing image {image!r}")

    persistent_volumes = _persistent_volume_contract(repo, prod, multi, project_name)
    return {
        "status": "passed",
        "project_name": project_name,
        "same_project_for_both_modes": True,
        "quiet_config_check": True,
        "prod_services": {name: prod_services[name]["image"] for name in sorted(prod_services)},
        "multi_services": {name: multi_services[name]["image"] for name in sorted(multi_services)},
        "profiles_checked": list(profiles),
        "persistent_volumes": persistent_volumes,
        "postgres_dependency": {
            "image": "postgres:16-alpine",
            "packaged": False,
            "pull_policy": "never",
        },
        "synthetic_environment_only": True,
    }


def common_overlay(backend_tag: str, frontend_tag: str) -> str:
    return (
        "# Generated release-candidate overlay. Literal tags prevent accidental image substitution.\n"
        "services:\n"
        "  backend:\n"
        f"    image: {backend_tag}\n"
        "    pull_policy: never\n"
        "  frontend:\n"
        f"    image: {frontend_tag}\n"
        "    pull_policy: never\n"
    )


def multi_overlay(backend_tag: str) -> str:
    return (
        "# Generated multi-instance overlay for every application service.\n"
        "services:\n"
        "  init:\n"
        f"    image: {backend_tag}\n"
        "    pull_policy: never\n"
        "  migrate:\n"
        f"    image: {backend_tag}\n"
        "    pull_policy: never\n"
        "  export-worker:\n"
        f"    image: {backend_tag}\n"
        "    pull_policy: never\n"
        "  ops:\n"
        f"    image: {backend_tag}\n"
        "    pull_policy: never\n"
        "  postgres:\n"
        "    pull_policy: never\n"
    )


def verify_script() -> str:
    return (
        "#!/bin/sh\n"
        "set -eu\n"
        "SCRIPT_DIR=$(CDPATH= cd -- \"$(dirname -- \"$0\")\" && pwd)\n"
        "exec python3 \"$SCRIPT_DIR/candidate.py\" verify --bundle \"$SCRIPT_DIR\"\n"
    )


def package_readme(
    candidate_version: str,
    backend_tag: str,
    frontend_tag: str,
    archive_sha: str,
    archive_size: int,
    backend_id: str,
    frontend_id: str,
    backend_config_digest: str,
    frontend_config_digest: str,
) -> str:
    return f"""# 离线灰度候选包

- 候选编号：`{candidate_version}`
- 后端标签：`{backend_tag}`
- 前端标签：`{frontend_tag}`
- 后端镜像 ID：`{backend_id}`
- 前端镜像 ID：`{frontend_id}`
- 后端 config digest：`{backend_config_digest}`
- 前端 config digest：`{frontend_config_digest}`
- 镜像归档：`{ARCHIVE_NAME}`
- 归档大小：`{archive_size}` bytes
- 归档 SHA256：`{archive_sha}`

本目录只含离线镜像、Compose overlay、校验脚本和元数据。没有生产口令、真实 dotenv、
业务数据、日志或构建上下文。当前候选的镜像、版本和构建证据沿用原始受控构建；更正包只
重新封装说明、校验器和文件摘要。

## 1. 离线校验

在包含本 README 的目录执行：

```sh
CANDIDATE_DIR="$(pwd -P)"
sha256sum -c "$CANDIDATE_DIR/SHA256SUMS"
python3 "$CANDIDATE_DIR/candidate.py" verify --bundle "$CANDIDATE_DIR"
"$CANDIDATE_DIR/verify.sh"
```

以上校验不调用 Docker、不联网，会检查清单、SHA256SUMS、归档成员安全、OCI blob 闭包、
标签、Docker 镜像 ID、config digest、架构和路径边界。必须先从独立可信渠道核对
`SHA256SUMS` 文件本身的 SHA256；校验和不是数字签名。

## 2. 离线加载

```sh
CANDIDATE_DIR="$(pwd -P)"
BACKEND_IMAGE='{backend_tag}'
FRONTEND_IMAGE='{frontend_tag}'
sha256sum -c "$CANDIDATE_DIR/SHA256SUMS"
docker load --input "$CANDIDATE_DIR/{ARCHIVE_NAME}"
docker image inspect "$BACKEND_IMAGE" "$FRONTEND_IMAGE"
```

标签必须解析为上方记录的镜像 ID。不得重打为 `:local`，不得使用 `:latest` 或其他现存应用镜像。

## 3. Compose 安全校验

先设置已解包的仓库根目录，再运行本包自带的合成配置检查。工具会在私有临时目录创建
随机合成环境文件，使用最小清洁进程环境、显式 `--env-file`、同一 Compose 项目和
`config --quiet`；不打印展开配置，不启动或拉取容器，只输出服务与持久卷身份摘要。

```sh
CANDIDATE_DIR="$(pwd -P)"
REPO_ROOT="${{REPO_ROOT:?set REPO_ROOT to the release repository root}}"
python3 "$CANDIDATE_DIR/candidate.py" compose-check \\
  --repo "$REPO_ROOT" \\
  --bundle "$CANDIDATE_DIR"
```

手工复核时必须使用新的私有合成环境文件；下面的路径仅通过变量提供，禁止指向真实 dotenv：

```sh
CANDIDATE_DIR="$(pwd -P)"
COMPOSE_ENV="$(mktemp /var/tmp/file-upload-synthetic.XXXXXXXX.env)"
COMPOSE_PROJECT_NAME="candidate-config-review"
umask 077
trap 'rm -f -- "$COMPOSE_ENV"' EXIT HUP INT TERM
SYNTHETIC_PORT="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')"
SYNTHETIC_DB_PASSWORD="$(openssl rand -hex 16)"
{{
  printf 'AUTH_SECRET_KEY=%s\\n' "$(openssl rand -hex 32)"
  printf 'AUTH_LEGACY_JWT_COMPAT=false\\n'
  printf 'ADMIN_ACCOUNT=candidate-admin\\n'
  printf 'ADMIN_PASSWORD=%s\\n' "$(openssl rand -hex 16)"
  printf 'ADMIN_EMAIL=candidate@example.invalid\\n'
  printf 'ADMIN_NAME=Candidate-Validation\\n'
  printf 'CORS_ORIGINS=http://127.0.0.1:%s\\n' "$SYNTHETIC_PORT"
  printf 'DATABASE_URL=postgresql+psycopg://candidate:%s@postgres:5432/candidate\\n' "$SYNTHETIC_DB_PASSWORD"
  printf 'POSTGRES_DB=candidate\\n'
  printf 'POSTGRES_USER=candidate\\n'
  printf 'POSTGRES_PASSWORD=%s\\n' "$SYNTHETIC_DB_PASSWORD"
  printf 'FRONTEND_PORT=%s\\n' "$SYNTHETIC_PORT"
  printf 'BACKEND_REPLICAS=1\\n'
}} > "$COMPOSE_ENV"
env -i \\
  PATH="$PATH" \\
  HOME="$HOME" \\
  DOCKER_CONFIG="${{DOCKER_CONFIG:-$HOME/.docker}}" \\
  COMPOSE_DISABLE_ENV_FILE=1 \\
  docker compose \\
  --project-name "$COMPOSE_PROJECT_NAME" \\
  --env-file "$COMPOSE_ENV" \\
  -f "$REPO_ROOT/docker-compose.prod.yml" \\
  -f "$CANDIDATE_DIR/{COMMON_OVERLAY_NAME}" \\
  config --quiet

env -i \\
  PATH="$PATH" \\
  HOME="$HOME" \\
  DOCKER_CONFIG="${{DOCKER_CONFIG:-$HOME/.docker}}" \\
  COMPOSE_DISABLE_ENV_FILE=1 \\
  docker compose \\
  --project-name "$COMPOSE_PROJECT_NAME" \\
  --env-file "$COMPOSE_ENV" \\
  -f "$REPO_ROOT/docker-compose.multi.yml" \\
  -f "$CANDIDATE_DIR/{COMMON_OVERLAY_NAME}" \\
  -f "$CANDIDATE_DIR/{MULTI_OVERLAY_NAME}" \\
  --profile bootstrap --profile migrate --profile ops \\
  config --quiet
```

不要直接运行裸 `docker compose config`：展开后的输出会包含合成或真实凭据。上例只显示
静默结果，且 `env -i` 防止宿主 `DATABASE_URL`、密钥等变量覆盖显式环境文件。

`compose-check` 同时确认两种模式使用同一项目名，并只打印持久卷身份而不创建或读取卷：

- single：既有 bind 路径必须解析为 `REPO_ROOT/data/backend`，容器目标为 `/data`。
- multi：命名卷必须为 `COMPOSE_PROJECT_NAME_postgres_data`、
  `COMPOSE_PROJECT_NAME_uploaded_files`、`COMPOSE_PROJECT_NAME_shared_tmp`，并分别挂载到
  PostgreSQL 数据目录、`/data/uploaded_files` 和 `/data/tmp`。

获独立审批后，完整部署命令必须继续显式使用同一 `COMPOSE_PROJECT_NAME`、同一
`--env-file`、经批准的基础 Compose 与候选 overlay，并在 `up` 中同时包含
`--detach --no-build --pull never`；不得使用裸 `up`。`--no-build` 禁止现场构建 Dockerfile，
`--pull never` 禁止自动拉取，缺失候选镜像时应失败关闭。具体采用单机还是多实例、服务范围、
启动顺序、迁移与回滚均由人工批准单决定，本文不预设模式。
多实例额外依赖 `postgres:16-alpine`，该镜像不在本包内，必须由受控仓库或离线介质另行
预加载；overlay 同样禁止自动拉取。单机 SQLite 模式不依赖 PostgreSQL。真实生产变量、
模式选择、迁移、回滚和放行必须由人工审批并保持 pending。
"""

def _relative_to_repo(repo: Path, path: Path) -> str:
    return path.resolve().relative_to(repo.resolve()).as_posix()


def package_file_metadata(bundle: Path, relative_names: Sequence[str]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for relative in relative_names:
        normalize_relpath(relative)
        path = bundle / relative
        if path.is_symlink() or not path.is_file():
            raise CandidateError(f"package file missing or unsafe: {relative}")
        result[relative] = {"sha256": sha256_file(path), "size": path.stat().st_size}
    return result


def write_checksums(bundle: Path, names: Sequence[str]) -> None:
    expected = sorted({MANIFEST_NAME, *names})
    lines = []
    for name in expected:
        normalize_relpath(name)
        path = bundle / name
        if path.is_symlink() or not path.is_file():
            raise CandidateError(f"cannot checksum missing package file: {name}")
        lines.append(f"{sha256_file(path)}  {name}\n")
    fd = os.open(bundle / CHECKSUMS_NAME, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.writelines(lines)


def _regular_files_under(root: Path) -> list[Path]:
    if root.is_symlink() or not root.is_dir():
        raise CandidateError(f"directory is missing or unsafe: {root}")
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise CandidateError(f"symlink rejected under delivery: {path.relative_to(root)}")
        if path.is_file():
            files.append(path)
        elif not path.is_dir():
            raise CandidateError(f"special file rejected under delivery: {path.relative_to(root)}")
    return files


def _directory_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in _regular_files_under(root):
        relative = path.relative_to(root).as_posix()
        digest.update(f"{relative}\t{path.stat().st_size}\t{sha256_file(path)}\n".encode("utf-8"))
    return digest.hexdigest()


def _copy_regular_file(source: Path, destination: Path, mode: int = 0o600) -> None:
    if source.is_symlink() or not source.is_file():
        raise CandidateError(f"source file is missing or unsafe: {source}")
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "wb") as output, source.open("rb") as input_handle:
        shutil.copyfileobj(input_handle, output, length=1024 * 1024)
    os.chmod(destination, mode)


def _write_outer_checksums(root: Path) -> None:
    names = []
    for path in _regular_files_under(root):
        relative = path.relative_to(root).as_posix()
        if relative == CHECKSUMS_NAME:
            continue
        names.append(relative)
    fd = os.open(root / CHECKSUMS_NAME, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        for name in sorted(names):
            normalize_relpath(name)
            handle.write(f"{sha256_file(root / name)}  {name}\n")


def decision_pending(manifest: Mapping[str, Any]) -> dict[str, Any]:
    images = {item.get("role"): item for item in manifest.get("images", [])}
    backend = images.get("backend")
    frontend = images.get("frontend")
    if not isinstance(backend, dict) or not isinstance(frontend, dict):
        raise CandidateError("candidate manifest misses backend/frontend images")
    return {
        "schemaVersion": 1,
        "recordType": "release-decision",
        "status": "pending",
        "candidate": {
            "reference": manifest["candidate_version"],
            "mode": "pending",
            "backendArtifactDigest": backend["image_id"],
            "frontendArtifactDigest": frontend["image_id"],
        },
        "window": {
            "start": None,
            "end": None,
            "interval": "pending",
            "endExclusive": True,
            "minimumSeconds": None,
            "environment": "pending",
            "cohort": "pending",
            "configuredSeconds": None,
        },
        "preflight": {
            "reference": "pending",
            "mode": "pending",
            "result": "pending",
            "completedAt": None,
        },
        "drills": {
            "acceptance": {"reference": "pending", "result": "pending"},
            "proxy": {"reference": "pending", "result": "pending"},
            "disasterRecovery": {"reference": "pending", "result": "pending"},
        },
        "controlledEntry": {
            "mechanism": "pending",
            "allowlistReference": "pending",
            "defaultDenyVerified": "pending",
            "candidateTargetVerified": "pending",
            "clientHeaderAuthorizationUsed": False,
        },
        "dataProtection": {
            "writeQuiesceCompleted": "pending",
            "databaseAndAttachmentSamePointBackupReference": "pending",
            "backupRestoreVerified": "pending",
            "migrationReference": "pending",
            "newWritesPreservedOnRollback": "pending",
            "sessionCompatibilityVerified": "pending",
        },
        "manualAcceptance": {
            role: {"status": "pending", "evidenceRef": "pending"}
            for role in ("admin", "teacher", "student")
        },
        "observation": {
            "tool": "ops/release/observe.py",
            "decision": "pending",
            "evidenceRef": "pending",
            "windowSeconds": None,
            "requestCount": None,
            "errorRate": None,
            "listP95Ms": None,
            "sampleComplete": False,
            "evaluatedAt": None,
        },
        "approvals": {
            role: {"status": "pending", "evidenceRef": "pending"}
            for role in ("releaseOwner", "securityAccess", "databaseStorage")
        },
        "rollback": {
            "targetReference": "pending",
            "compatibilityVerified": "pending",
            "decision": "pending",
            "evidenceRef": "pending",
        },
        "finalDecision": "pending",
        "notes": "候选编号与后端/前端镜像 ID 已预填；模式、窗口、生产预检、演练、审批、回滚和放行均待人工确认。",
    }


def _assert_shell_docs_safe(text: str, name: str) -> None:
    forbidden = ("<本目录>", "<唯一版本>", "<唯一名称>", "<UTC时间>", "<UTC>", "<随机串>")
    found = [value for value in forbidden if value in text]
    if found:
        raise CandidateError(f"{name} still contains unsafe shell placeholders: {found}")


def _manifest_image(manifest: Mapping[str, Any], role: str) -> Mapping[str, Any]:
    matches = [item for item in manifest.get("images", []) if item.get("role") == role]
    if len(matches) != 1:
        raise CandidateError(f"candidate manifest must contain exactly one {role} image")
    return matches[0]


def repackage_bundle(source: Path, output: Path, repo: Path) -> dict[str, Any]:
    """Repackage documentation/verifier while preserving image and build evidence."""

    source = source.resolve()
    output = output.resolve()
    if source.is_symlink() or not source.is_dir():
        raise CandidateError("repackage source bundle is missing or unsafe")
    if not output.is_relative_to(Path("/var/tmp")):
        raise CandidateError("repackage output must be a new directory under /var/tmp")
    if output.exists():
        raise CandidateError(f"refusing to overwrite repackage output: {output}")
    if not output.parent.is_dir():
        raise CandidateError(f"repackage output parent does not exist: {output.parent}")

    source_before = _directory_digest(source)
    source_verification = verify_bundle(source)
    source_manifest = json.loads((source / MANIFEST_NAME).read_text(encoding="utf-8"))
    if not isinstance(source_manifest, dict):
        raise CandidateError("source manifest is malformed")
    archive_sha = sha256_file(source / ARCHIVE_NAME)
    original_archive_meta = source_manifest.get("archive") or {}
    if archive_sha != original_archive_meta.get("sha256"):
        raise CandidateError("source image archive does not match its original evidence")

    backend = _manifest_image(source_manifest, "backend")
    frontend = _manifest_image(source_manifest, "frontend")
    backend_id = str(backend.get("image_id"))
    frontend_id = str(frontend.get("image_id"))
    backend_config = str(backend.get("config_digest"))
    frontend_config = str(frontend.get("config_digest"))
    if not IMAGE_ID_RE.fullmatch(backend_id) or not IMAGE_ID_RE.fullmatch(frontend_id):
        raise CandidateError("source manifest image IDs are invalid")
    expected_common = common_overlay(str(backend["tag"]), str(frontend["tag"]))
    expected_multi = multi_overlay(str(backend["tag"]))
    if (source / COMMON_OVERLAY_NAME).read_text(encoding="utf-8") != expected_common:
        raise CandidateError("source common overlay does not match candidate tags")
    if (source / MULTI_OVERLAY_NAME).read_text(encoding="utf-8") != expected_multi:
        raise CandidateError("source multi overlay does not match candidate tags")

    docs_path = repo / "docs" / "release" / "candidate.md"
    if docs_path.is_symlink() or not docs_path.is_file():
        raise CandidateError("candidate documentation is missing or unsafe")
    docs_text = docs_path.read_text(encoding="utf-8")
    _assert_shell_docs_safe(docs_text, "docs/release/candidate.md")

    output.mkdir(mode=0o700)
    success = False
    try:
        for name in (ARCHIVE_NAME, COMMON_OVERLAY_NAME, MULTI_OVERLAY_NAME, VERIFY_SCRIPT_NAME):
            _copy_regular_file(source / name, output / name, 0o700 if name == VERIFY_SCRIPT_NAME else 0o600)
        readme_text = package_readme(
            str(source_manifest["candidate_version"]),
            str(backend["tag"]),
            str(frontend["tag"]),
            archive_sha,
            int(original_archive_meta["size_bytes"]),
            backend_id,
            frontend_id,
            backend_config,
            frontend_config,
        )
        _assert_shell_docs_safe(readme_text, "candidate/README.md")
        write_private_file(output / PACKAGE_README_NAME, readme_text.encode("utf-8"), 0o600)
        write_private_file(output / "candidate.md", docs_text.encode("utf-8"), 0o600)
        write_private_file(output / "candidate.py", Path(__file__).read_bytes(), 0o700)

        manifest = json.loads(json.dumps(source_manifest))
        evidence_keys = (
            "schema_version",
            "candidate_version",
            "built_at",
            "builder",
            "base_commit_requested",
            "base_commit",
            "working_tree_dirty",
            "dirty_source_included",
            "source_tree_sha256",
            "contexts",
            "config_files",
            "build_adaptations",
            "images",
            "archive",
            "compose",
            "smoke",
            "commands",
            "external_dependencies",
            "safety",
            "manual_items",
            "verification",
        )
        for key in evidence_keys:
            if manifest.get(key) != source_manifest.get(key):
                raise CandidateError(f"build evidence changed while repackaging: {key}")
        manifest["files"] = package_file_metadata(output, PACKAGE_FILE_NAMES)
        write_private_file(output / MANIFEST_NAME, json_bytes(manifest), 0o600)
        write_checksums(output, PACKAGE_FILE_NAMES)
        verification = verify_bundle(output)
        if sha256_file(output / ARCHIVE_NAME) != archive_sha:
            raise CandidateError("image archive bytes changed during repackaging")
        if _directory_digest(source) != source_before:
            raise CandidateError("source bundle changed during repackaging")
        success = True
        return {
            "status": "repackaged-and-verified",
            "source_bundle": str(source),
            "source_unchanged": True,
            "source_verification": source_verification["status"],
            "output_bundle": str(output),
            "candidate_version": manifest["candidate_version"],
            "built_at_preserved": manifest["built_at"],
            "backend_tag": backend["tag"],
            "backend_image_id": backend_id,
            "frontend_tag": frontend["tag"],
            "frontend_image_id": frontend_id,
            "archive_sha256": archive_sha,
            "verification": verification,
        }
    finally:
        if not success:
            shutil.rmtree(output, ignore_errors=True)


def delivery_source_paths(repo: Path) -> list[str]:
    fixed = [
        "docker-compose.prod.yml",
        "docker-compose.multi.yml",
        "ops/release/candidate.py",
        "ops/release/observe.py",
        "ops/release/preflight.py",
        "docs/release/README.md",
        "docs/release/candidate.md",
        "docs/release/decision.example.json",
        "docs/release/preflight.md",
        "DEPLOY.md",
        "docs/upgrade-guide.md",
    ]
    extension_root = repo / "docs" / "extensions"
    if extension_root.is_symlink() or not extension_root.is_dir():
        raise CandidateError("docs/extensions is missing or unsafe")
    extensions = [
        path.relative_to(repo).as_posix()
        for path in sorted(extension_root.rglob("*.md"))
        if path.is_file() and not path.is_symlink()
    ]
    if not extensions:
        raise CandidateError("docs/extensions contains no markdown files")
    return [*fixed, *extensions]


def _create_delivery_archive(delivery: Path) -> Path:
    archive = delivery.parent / f"{delivery.name}.tar.gz"
    if archive.exists():
        raise CandidateError(f"refusing to overwrite delivery archive: {archive}")
    fd = os.open(archive, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=6, mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
                for path in _regular_files_under(delivery):
                    relative = path.relative_to(delivery).as_posix()
                    info = tar.gettarinfo(str(path), arcname=f"{delivery.name}/{relative}")
                    info.uid = 0
                    info.gid = 0
                    info.uname = ""
                    info.gname = ""
                    info.mtime = 0
                    info.mode = 0o700 if path.stat().st_mode & stat.S_IXUSR else 0o600
                    with path.open("rb") as handle:
                        tar.addfile(info, handle)
    return archive


def _extract_delivery_archive(archive: Path, destination: Path) -> Path:
    archive_file, members = _tar_members(archive)
    try:
        for name, member in members.items():
            if member.isdir():
                continue
            target = destination / name
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            source_handle = archive_file.extractfile(member)
            if source_handle is None:
                raise CandidateError(f"cannot read delivery archive member: {name}")
            with source_handle, target.open("xb") as output:
                shutil.copyfileobj(source_handle, output, length=1024 * 1024)
            os.chmod(target, 0o700 if member.mode & stat.S_IXUSR else 0o600)
    finally:
        archive_file.close()
    roots = [path for path in destination.iterdir() if path.is_dir()]
    if len(roots) != 1:
        raise CandidateError("delivery archive must contain exactly one top-level directory")
    return roots[0]


def verify_outer_delivery(delivery: Path) -> dict[str, Any]:
    delivery = delivery.resolve()
    if delivery.is_symlink() or not delivery.is_dir():
        raise CandidateError("delivery root is missing or unsafe")
    sums_path = delivery / CHECKSUMS_NAME
    checksums = _parse_checksums(sums_path)
    actual = {
        path.relative_to(delivery).as_posix()
        for path in _regular_files_under(delivery)
        if path.relative_to(delivery).as_posix() != CHECKSUMS_NAME
    }
    if set(checksums) != actual:
        missing = sorted(actual - set(checksums))
        unexpected = sorted(set(checksums) - actual)
        raise CandidateError(f"outer delivery membership mismatch; missing={missing}, unexpected={unexpected}")
    for relative, expected in checksums.items():
        path = delivery / relative
        if sha256_file(path) != expected:
            raise CandidateError(f"outer delivery hash mismatch: {relative}")
    candidate = delivery / "candidate"
    verify_bundle(candidate)
    candidate_entries = {path.name for path in candidate.iterdir()}
    if CHECKSUMS_NAME in candidate_entries and candidate_entries != {
        MANIFEST_NAME,
        CHECKSUMS_NAME,
        *PACKAGE_FILE_NAMES,
    }:
        raise CandidateError("inner candidate inventory is malformed")
    if (candidate / f"{candidate.name}.tar.gz").exists():
        raise CandidateError("outer archive must not be inside inner candidate")
    return {
        "status": "passed",
        "files_checked": len(checksums),
        "candidate_nested": True,
        "outer_files_not_in_inner_whitelist": True,
    }


def deliver(source_bundle: Path, output: Path, repo: Path) -> dict[str, Any]:
    source_bundle = source_bundle.resolve()
    output = output.resolve()
    if not output.is_relative_to(Path("/var/tmp")):
        raise CandidateError("delivery output must be a new directory under /var/tmp")
    if output.exists():
        raise CandidateError(f"refusing to overwrite delivery output: {output}")
    if not output.parent.is_dir():
        raise CandidateError(f"delivery output parent does not exist: {output.parent}")

    source_before = _directory_digest(source_bundle)
    output.mkdir(mode=0o700)
    archive: Path | None = None
    success = False
    try:
        candidate_dir = output / "candidate"
        repackage_result = repackage_bundle(source_bundle, candidate_dir, repo)
        for relative in delivery_source_paths(repo):
            source = repo / relative
            destination = output / relative
            _copy_regular_file(source, destination, 0o700 if source.stat().st_mode & stat.S_IXUSR else 0o600)
        candidate_manifest = json.loads((candidate_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
        decision = decision_pending(candidate_manifest)
        write_private_file(output / "decision.pending.json", json_bytes(decision), 0o600)
        _write_outer_checksums(output)
        archive = _create_delivery_archive(output)

        unpack_parent = Path(tempfile.mkdtemp(prefix="file-upload-delivery-unpack-", dir="/var/tmp"))
        compose_work = Path(tempfile.mkdtemp(prefix="file-upload-delivery-compose-", dir="/var/tmp"))
        try:
            extracted = _extract_delivery_archive(archive, unpack_parent)
            outer_verification = verify_outer_delivery(extracted)
            extracted_candidate = extracted / "candidate"
            extracted_manifest = json.loads(
                (extracted_candidate / MANIFEST_NAME).read_text(encoding="utf-8")
            )
            backend = _manifest_image(extracted_manifest, "backend")
            frontend = _manifest_image(extracted_manifest, "frontend")
            compose_verification = validate_compose_overlays(
                extracted,
                compose_work,
                str(backend["tag"]),
                str(frontend["tag"]),
                extracted_candidate / COMMON_OVERLAY_NAME,
                extracted_candidate / MULTI_OVERLAY_NAME,
            )
            candidate_verification = verify_bundle(extracted_candidate)
        finally:
            shutil.rmtree(unpack_parent, ignore_errors=True)
            shutil.rmtree(compose_work, ignore_errors=True)

        if _directory_digest(source_bundle) != source_before:
            raise CandidateError("original source candidate changed during delivery")
        success = True
        return {
            "status": "delivered-and-verified",
            "delivery_root": str(output),
            "candidate_directory": str(output / "candidate"),
            "archive": {
                "path": str(archive),
                "size_bytes": archive.stat().st_size,
                "sha256": sha256_file(archive),
            },
            "outer_sha256sums": {
                "path": str(output / CHECKSUMS_NAME),
                "sha256": sha256_file(output / CHECKSUMS_NAME),
            },
            "candidate_version": candidate_manifest["candidate_version"],
            "backend_tag": backend["tag"],
            "backend_image_id": backend["image_id"],
            "frontend_tag": frontend["tag"],
            "frontend_image_id": frontend["image_id"],
            "repackage": repackage_result,
            "outer_verification": outer_verification,
            "clean_unpack_candidate_verification": candidate_verification,
            "clean_unpack_compose_verification": compose_verification,
            "original_source_unchanged": True,
        }
    finally:
        if not success:
            shutil.rmtree(output, ignore_errors=True)
            if archive is not None:
                try:
                    archive.unlink()
                except FileNotFoundError:
                    pass


def _parse_checksums(path: Path) -> dict[str, str]:
    if path.is_symlink() or not path.is_file():
        raise CandidateError("SHA256SUMS is missing or unsafe")
    result: dict[str, str] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        match = re.fullmatch(r"([0-9a-f]{64})  ([^\r\n]+)", line)
        if not match:
            raise CandidateError(f"malformed SHA256SUMS line {number}")
        digest, name = match.groups()
        normalize_relpath(name)
        if name in result:
            raise CandidateError(f"duplicate SHA256SUMS entry: {name}")
        result[name] = digest
    if not result:
        raise CandidateError("SHA256SUMS is empty")
    return result


def _tar_members(archive_path: Path) -> tuple[tarfile.TarFile, dict[str, tarfile.TarInfo]]:
    try:
        archive = tarfile.open(archive_path, mode="r:gz")
    except (tarfile.TarError, OSError) as exc:
        raise CandidateError("docker image archive is not a readable gzip tar") from exc
    members = archive.getmembers()
    if len(members) > 200_000:
        archive.close()
        raise CandidateError("docker image archive has too many members")
    by_name: dict[str, tarfile.TarInfo] = {}
    total_size = 0
    for member in members:
        name = member.name
        normalize_relpath(name)
        if name in by_name:
            archive.close()
            raise CandidateError(f"duplicate docker archive member: {name}")
        if not (member.isfile() or member.isdir()):
            archive.close()
            raise CandidateError(f"docker archive contains a link or special file: {name}")
        if member.size < 0 or member.size > 20 * 1024**3:
            archive.close()
            raise CandidateError(f"docker archive member has unsafe size: {name}")
        total_size += member.size
        if total_size > 50 * 1024**3:
            archive.close()
            raise CandidateError("docker image archive is unreasonably large")
        by_name[name] = member
    return archive, by_name


def _read_tar_member(archive: tarfile.TarFile, members: Mapping[str, tarfile.TarInfo], name: str) -> bytes:
    member = members.get(name)
    if member is None or not member.isfile():
        raise CandidateError(f"required docker archive member missing: {name}")
    handle = archive.extractfile(member)
    if handle is None:
        raise CandidateError(f"cannot read docker archive member: {name}")
    with handle:
        return handle.read()


def _hash_tar_member(archive: tarfile.TarFile, member: tarfile.TarInfo) -> str:
    handle = archive.extractfile(member)
    if handle is None:
        raise CandidateError(f"cannot read docker archive member: {member.name}")
    digest = hashlib.sha256()
    with handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _descriptor_path(descriptor: Any) -> tuple[str, str]:
    if not isinstance(descriptor, dict):
        raise CandidateError("OCI descriptor is not an object")
    digest = descriptor.get("digest")
    if not isinstance(digest, str) or not IMAGE_ID_RE.fullmatch(digest):
        raise CandidateError("OCI descriptor digest is invalid")
    name = digest.split(":", 1)[1]
    path = f"blobs/sha256/{name}"
    size = descriptor.get("size")
    if not isinstance(size, int) or size < 0:
        raise CandidateError(f"OCI descriptor size is invalid: {path}")
    return path, name


def _require_blob(
    archive: tarfile.TarFile,
    members: Mapping[str, tarfile.TarInfo],
    descriptor: Any,
    *,
    hash_cache: dict[str, str] | None = None,
) -> tuple[str, bytes | None]:
    path, expected_digest = _descriptor_path(descriptor)
    member = members.get(path)
    if member is None or not member.isfile():
        raise CandidateError(f"OCI descriptor points to a missing blob: {path}")
    expected_size = descriptor["size"]
    if member.size != expected_size:
        raise CandidateError(f"OCI descriptor size mismatch: {path}")
    cache = hash_cache if hash_cache is not None else {}
    actual_digest = cache.get(path)
    if actual_digest is None:
        actual_digest = _hash_tar_member(archive, member)
        cache[path] = actual_digest
    if actual_digest != expected_digest:
        raise CandidateError(f"OCI blob content digest mismatch: {path}")
    media_type = descriptor.get("mediaType", "")
    data: bytes | None = None
    if "json" in media_type:
        data = _read_tar_member(archive, members, path)
    return path, data


def _validate_oci_closure(
    archive: tarfile.TarFile,
    members: Mapping[str, tarfile.TarInfo],
    legacy_entries: Mapping[str, Mapping[str, Any]],
) -> tuple[set[str], list[dict[str, Any]]]:
    layout_data = _read_tar_member(archive, members, "oci-layout")
    index_data = _read_tar_member(archive, members, "index.json")
    try:
        layout = json.loads(layout_data)
        root_index = json.loads(index_data)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CandidateError("OCI layout/index JSON is invalid") from exc
    if layout != {"imageLayoutVersion": "1.0.0"}:
        raise CandidateError("unsupported OCI layout metadata")
    if (
        not isinstance(root_index, dict)
        or root_index.get("schemaVersion") != 2
        or root_index.get("mediaType") != "application/vnd.oci.image.index.v1+json"
        or not isinstance(root_index.get("manifests"), list)
    ):
        raise CandidateError("OCI root index is malformed")

    expected_files = {"manifest.json", "index.json", "oci-layout"}
    hash_cache: dict[str, str] = {}
    seen_tags: set[str] = set()
    resolved_images: list[dict[str, Any]] = []

    for root_descriptor in root_index["manifests"]:
        if not isinstance(root_descriptor, dict):
            raise CandidateError("OCI root descriptor is malformed")
        if root_descriptor.get("mediaType") != "application/vnd.oci.image.index.v1+json":
            raise CandidateError("OCI candidate must be represented by an image index")
        annotations = root_descriptor.get("annotations") or {}
        image_name = annotations.get("io.containerd.image.name")
        if not isinstance(image_name, str) or not image_name.startswith("docker.io/library/"):
            raise CandidateError("OCI candidate image name annotation is missing")
        tag = image_name.removeprefix("docker.io/library/")
        if tag in seen_tags:
            raise CandidateError(f"duplicate OCI candidate tag: {tag}")
        seen_tags.add(tag)
        child_index_path, child_index_data = _require_blob(
            archive, members, root_descriptor, hash_cache=hash_cache
        )
        expected_files.add(child_index_path)
        if child_index_data is None:
            raise CandidateError("OCI child image index is not JSON")
        try:
            child_index = json.loads(child_index_data)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CandidateError("OCI child image index is invalid") from exc
        if (
            not isinstance(child_index, dict)
            or child_index.get("schemaVersion") != 2
            or child_index.get("mediaType") != "application/vnd.oci.image.index.v1+json"
            or not isinstance(child_index.get("manifests"), list)
        ):
            raise CandidateError("OCI child image index is malformed")

        primary: list[dict[str, Any]] = []
        attestations = 0
        for manifest_descriptor in child_index["manifests"]:
            if not isinstance(manifest_descriptor, dict):
                raise CandidateError("OCI child manifest descriptor is malformed")
            if manifest_descriptor.get("mediaType") != "application/vnd.oci.image.manifest.v1+json":
                raise CandidateError("OCI child has an unsupported manifest media type")
            manifest_path, manifest_data = _require_blob(
                archive, members, manifest_descriptor, hash_cache=hash_cache
            )
            expected_files.add(manifest_path)
            if manifest_data is None:
                raise CandidateError("OCI image manifest is not JSON")
            try:
                image_manifest = json.loads(manifest_data)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise CandidateError("OCI image manifest is invalid") from exc
            if not isinstance(image_manifest, dict) or image_manifest.get("schemaVersion") != 2:
                raise CandidateError("OCI image manifest is malformed")
            config_descriptor = image_manifest.get("config")
            layers = image_manifest.get("layers")
            if not isinstance(config_descriptor, dict) or not isinstance(layers, list):
                raise CandidateError("OCI image manifest misses config/layers")
            config_path, config_data = _require_blob(
                archive, members, config_descriptor, hash_cache=hash_cache
            )
            expected_files.add(config_path)
            if config_data is None:
                raise CandidateError("OCI image config is not JSON")
            layer_paths: list[str] = []
            for layer_descriptor in layers:
                layer_path, _ = _require_blob(
                    archive, members, layer_descriptor, hash_cache=hash_cache
                )
                expected_files.add(layer_path)
                layer_paths.append(layer_path)
            platform = manifest_descriptor.get("platform") or {}
            architecture = platform.get("architecture")
            operating_system = platform.get("os")
            if architecture == "amd64" and operating_system == "linux":
                primary.append(
                    {
                        "tag": tag,
                        "image_id": str(root_descriptor["digest"]),
                        "config_digest": "sha256:" + config_path.rsplit("/", 1)[-1],
                        "config_path": config_path,
                        "layer_paths": layer_paths,
                        "architecture": architecture,
                        "os": operating_system,
                    }
                )
            elif architecture == "unknown" and operating_system == "unknown":
                annotations = manifest_descriptor.get("annotations") or {}
                if annotations.get("vnd.docker.reference.type") != "attestation-manifest":
                    raise CandidateError(f"unexpected OCI unknown-platform manifest for {tag}")
                attestations += 1
            else:
                raise CandidateError(f"unexpected OCI platform for {tag}: {platform!r}")

        if len(primary) != 1:
            raise CandidateError(f"OCI tag {tag} must contain exactly one linux/amd64 image")
        if attestations > 1:
            raise CandidateError(f"OCI tag {tag} contains multiple attestation manifests")
        resolved_images.append(primary[0])

    if seen_tags != set(legacy_entries):
        raise CandidateError(
            f"OCI tag set mismatch: expected {sorted(legacy_entries)}, found {sorted(seen_tags)}"
        )
    for image in resolved_images:
        legacy = legacy_entries[image["tag"]]
        if image["config_path"] != legacy["config_path"]:
            raise CandidateError(f"OCI/legacy config mismatch for {image['tag']}")
        if image["layer_paths"] != legacy["layer_paths"]:
            raise CandidateError(f"OCI/legacy layer mismatch for {image['tag']}")
    return expected_files, resolved_images


def validate_docker_archive(
    archive_path: Path,
    expected_images: Sequence[Mapping[str, Any]],
    *,
    candidate_version: str,
    base_commit: str,
    source_digest: str,
) -> dict[str, Any]:
    expected_by_tag: dict[str, Mapping[str, Any]] = {}
    for image in expected_images:
        tag = str(image.get("tag", ""))
        image_id = str(image.get("image_id", ""))
        if not tag or tag in expected_by_tag:
            raise CandidateError("manifest image tags are missing or duplicated")
        if not IMAGE_ID_RE.fullmatch(image_id):
            raise CandidateError(f"manifest image ID is invalid for {tag}")
        expected_by_tag[tag] = image

    archive, members = _tar_members(archive_path)
    try:
        try:
            manifest_value = json.loads(_read_tar_member(archive, members, "manifest.json"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CandidateError("docker save manifest.json is invalid") from exc
        if not isinstance(manifest_value, list) or not manifest_value:
            raise CandidateError("docker save manifest.json has an unexpected shape")

        archive_tags: dict[str, Mapping[str, Any]] = {}
        legacy_entries: dict[str, dict[str, Any]] = {}
        expected_files = {"manifest.json"}
        hash_cache: dict[str, str] = {}
        image_results: list[dict[str, Any]] = []
        for entry in manifest_value:
            if not isinstance(entry, dict):
                raise CandidateError("docker save manifest entry is not an object")
            config_name = normalize_relpath(str(entry.get("Config", "")))
            layers = entry.get("Layers")
            repo_tags = entry.get("RepoTags")
            if not isinstance(layers, list) or not isinstance(repo_tags, list) or not repo_tags:
                raise CandidateError("docker save manifest entry misses Layers/RepoTags")
            if len(repo_tags) != 1 or not isinstance(repo_tags[0], str):
                raise CandidateError("each saved candidate image must have exactly one tag")
            tag = repo_tags[0]
            if tag in archive_tags:
                raise CandidateError(f"duplicate image tag in docker archive: {tag}")
            normalized_layers = [normalize_relpath(str(layer)) for layer in layers]
            if not normalized_layers:
                raise CandidateError(f"image has no layers: {tag}")
            for layer_name in normalized_layers:
                if layer_name not in members or not members[layer_name].isfile():
                    raise CandidateError(f"docker archive misses layer {layer_name} for {tag}")
                expected_files.add(layer_name)
                if _hash_tar_member(archive, members[layer_name]) != layer_name.rsplit("/", 1)[-1]:
                    raise CandidateError(f"docker archive layer digest mismatch: {layer_name}")
            config_data = _read_tar_member(archive, members, config_name)
            expected_files.add(config_name)
            config_digest = "sha256:" + sha256_bytes(config_data)
            if config_name.rsplit("/", 1)[-1] != config_digest.split(":", 1)[1]:
                raise CandidateError(f"docker archive config digest mismatch: {config_name}")
            try:
                config_value = json.loads(config_data)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise CandidateError(f"image config is invalid JSON: {tag}") from exc
            if not isinstance(config_value, dict):
                raise CandidateError(f"image config has unexpected shape: {tag}")
            labels = (config_value.get("config") or {}).get("Labels") or {}
            if labels.get("com.file-upload-system.candidate.version") != candidate_version:
                raise CandidateError(f"candidate version label mismatch: {tag}")
            if labels.get("org.opencontainers.image.revision") != base_commit:
                raise CandidateError(f"base revision label mismatch: {tag}")
            if labels.get("com.file-upload-system.candidate.source-sha256") != source_digest:
                raise CandidateError(f"source digest label mismatch: {tag}")
            archive_tags[tag] = entry
            legacy_entries[tag] = {
                "config_path": config_name,
                "layer_paths": normalized_layers,
            }
            image_results.append(
                {
                    "tag": tag,
                    "image_id": config_digest,
                    "config_digest": config_digest,
                    "architecture": config_value.get("architecture"),
                    "os": config_value.get("os"),
                    "config_path": config_name,
                    "layer_count": len(normalized_layers),
                    "repo_tags": repo_tags,
                }
            )

        has_index = "index.json" in members
        has_layout = "oci-layout" in members
        if has_index != has_layout:
            raise CandidateError("incomplete OCI archive metadata")
        oci_result: dict[str, Any] | None = None
        if has_index:
            oci_files, oci_images = _validate_oci_closure(archive, members, legacy_entries)
            expected_files.update(oci_files)
            oci_by_tag = {item["tag"]: item for item in oci_images}
            for item in image_results:
                item["image_id"] = oci_by_tag[item["tag"]]["image_id"]
                item["config_digest"] = oci_by_tag[item["tag"]]["config_digest"]
            oci_result = {"images": oci_images, "blob_count": len(oci_files)}
    finally:
        archive.close()

    if set(archive_tags) != set(expected_by_tag):
        raise CandidateError(
            f"saved tag set mismatch: expected {sorted(expected_by_tag)}, found {sorted(archive_tags)}"
        )
    regular_files = {name for name, member in members.items() if member.isfile()}
    if regular_files != expected_files:
        missing = sorted(expected_files - regular_files)
        unexpected = sorted(regular_files - expected_files)
        raise CandidateError(f"docker archive membership mismatch; missing={missing}, unexpected={unexpected}")

    results_by_tag = {item["tag"]: item for item in image_results}
    for tag, expected in expected_by_tag.items():
        actual = results_by_tag[tag]
        if actual["image_id"] != expected["image_id"]:
            raise CandidateError(f"immutable image ID mismatch for {tag}")
        if expected.get("config_digest") and actual["config_digest"] != expected["config_digest"]:
            raise CandidateError(f"image config digest mismatch for {tag}")
        if expected.get("architecture") and actual.get("architecture") != expected.get("architecture"):
            raise CandidateError(f"architecture mismatch for {tag}")
        if expected.get("os") and actual.get("os") != expected.get("os"):
            raise CandidateError(f"OS mismatch for {tag}")
    return {
        "status": "passed",
        "tags": sorted(archive_tags),
        "images": sorted(image_results, key=lambda item: item["tag"]),
        "member_count": len(members),
        "oci_metadata": oci_result,
    }


def _validate_context_manifest(contexts: Any) -> None:
    if not isinstance(contexts, dict) or set(contexts) != {"backend", "frontend"}:
        raise CandidateError("manifest contexts must contain exactly backend and frontend")
    for name, context in contexts.items():
        if not isinstance(context, dict) or not isinstance(context.get("files"), list):
            raise CandidateError(f"manifest context is malformed: {name}")
        digest = context.get("tree_sha256")
        if not isinstance(digest, str) or not HASH_RE.fullmatch(digest):
            raise CandidateError(f"manifest context digest is malformed: {name}")
        if tree_digest(context["files"], prefix=f"{name}/") != digest:
            raise CandidateError(f"manifest context digest mismatch: {name}")
        for item in context["files"]:
            if not isinstance(item, dict):
                raise CandidateError(f"manifest context entry is malformed: {name}")
            relative = normalize_relpath(str(item.get("path", "")))
            if is_sensitive_path(f"{name}/{relative}", allowed_dotfiles={".dockerignore"}):
                raise CandidateError(f"sensitive path found in build context: {name}/{relative}")
            if not HASH_RE.fullmatch(str(item.get("sha256", ""))):
                raise CandidateError(f"malformed source digest: {name}/{relative}")
            if not isinstance(item.get("size"), int) or item["size"] < 0:
                raise CandidateError(f"malformed source size: {name}/{relative}")


def verify_bundle(bundle: Path) -> dict[str, Any]:
    """Verify a package without Docker, the repository, or network access."""

    bundle = bundle.resolve()
    if bundle.is_symlink() or not bundle.is_dir():
        raise CandidateError("bundle directory is missing or unsafe")
    manifest_path = bundle / MANIFEST_NAME
    sums_path = bundle / CHECKSUMS_NAME
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise CandidateError("manifest.json is missing or unsafe")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CandidateError("manifest.json is invalid") from exc
    if not isinstance(manifest, dict):
        raise CandidateError("manifest.json must be an object")
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise CandidateError("unsupported manifest schema version")
    candidate_version = manifest.get("candidate_version")
    if not isinstance(candidate_version, str) or not VERSION_RE.fullmatch(candidate_version):
        raise CandidateError("manifest candidate version is invalid")
    base_commit = manifest.get("base_commit")
    if not isinstance(base_commit, str) or not re.fullmatch(r"[0-9a-f]{40}", base_commit):
        raise CandidateError("manifest base commit is invalid")
    source_digest = manifest.get("source_tree_sha256")
    if not isinstance(source_digest, str) or not HASH_RE.fullmatch(source_digest):
        raise CandidateError("manifest source tree digest is invalid")

    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise CandidateError("manifest file map is missing")
    for relative, metadata in files.items():
        normalize_relpath(relative)
        if not isinstance(metadata, dict):
            raise CandidateError(f"manifest file metadata is malformed: {relative}")
        if not HASH_RE.fullmatch(str(metadata.get("sha256", ""))):
            raise CandidateError(f"manifest file digest is malformed: {relative}")
        if not isinstance(metadata.get("size"), int) or metadata["size"] < 0:
            raise CandidateError(f"manifest file size is malformed: {relative}")

    expected_bundle_files = {MANIFEST_NAME, CHECKSUMS_NAME, *files.keys()}
    actual_bundle_files: set[str] = set()
    for child in bundle.iterdir():
        if child.is_symlink() or not child.is_file():
            raise CandidateError(f"unexpected non-regular bundle entry: {child.name}")
        actual_bundle_files.add(child.name)
    if actual_bundle_files != expected_bundle_files:
        missing = sorted(expected_bundle_files - actual_bundle_files)
        unexpected = sorted(actual_bundle_files - expected_bundle_files)
        raise CandidateError(f"bundle membership mismatch; missing={missing}, unexpected={unexpected}")

    checksums = _parse_checksums(sums_path)
    expected_checksum_names = {MANIFEST_NAME, *files.keys()}
    if set(checksums) != expected_checksum_names:
        missing = sorted(expected_checksum_names - set(checksums))
        unexpected = sorted(set(checksums) - expected_checksum_names)
        raise CandidateError(f"SHA256SUMS membership mismatch; missing={missing}, unexpected={unexpected}")
    if sha256_file(manifest_path) != checksums[MANIFEST_NAME]:
        raise CandidateError("manifest.json SHA256 mismatch")
    for relative, metadata in files.items():
        path = bundle / relative
        if sha256_file(path) != metadata["sha256"] or path.stat().st_size != metadata["size"]:
            raise CandidateError(f"package file hash/size mismatch: {relative}")
        if checksums[relative] != metadata["sha256"]:
            raise CandidateError(f"SHA256SUMS mismatch: {relative}")

    images = manifest.get("images")
    if not isinstance(images, list) or {item.get("role") for item in images if isinstance(item, dict)} != {
        "backend",
        "frontend",
    }:
        raise CandidateError("manifest must describe one backend and one frontend image")
    if any(not isinstance(item.get("tag"), str) or not item["tag"] for item in images):  # type: ignore[union-attr]
        raise CandidateError("manifest image tag is missing")
    for image in images:
        if not IMAGE_ID_RE.fullmatch(str(image.get("image_id", ""))):
            raise CandidateError(f"manifest image ID is invalid: {image.get('tag')}")

    contexts = manifest.get("contexts")
    _validate_context_manifest(contexts)
    combined_context_digest = hashlib.sha256()
    for name in ("backend", "frontend"):
        combined_context_digest.update(
            f"{name}\t{contexts[name]['tree_sha256']}\n".encode("utf-8")
        )
    if combined_context_digest.hexdigest() != source_digest:
        raise CandidateError("combined source tree digest mismatch")

    archive_info = manifest.get("archive")
    if not isinstance(archive_info, dict) or archive_info.get("path") != ARCHIVE_NAME:
        raise CandidateError("manifest archive metadata is missing")
    archive_path = bundle / ARCHIVE_NAME
    if archive_path not in {bundle / item for item in files}:
        raise CandidateError("image archive is not covered by the file map")
    archive_verified = validate_docker_archive(
        archive_path,
        images,
        candidate_version=candidate_version,
        base_commit=base_commit,
        source_digest=source_digest,
    )
    if archive_info.get("sha256") != files[ARCHIVE_NAME]["sha256"]:
        raise CandidateError("manifest archive digest disagrees with file map")

    return {
        "status": "passed",
        "mode": "offline-no-docker-no-network",
        "candidate_version": candidate_version,
        "base_commit": base_commit,
        "source_tree_sha256": source_digest,
        "archive_sha256": files[ARCHIVE_NAME]["sha256"],
        "archive_size": files[ARCHIVE_NAME]["size"],
        "images": archive_verified["images"],
        "files_checked": len(files),
        "bytes_checked": sum(metadata["size"] for metadata in files.values()),
    }


def build(args: argparse.Namespace) -> dict[str, Any]:
    repo = Path(args.repo).resolve()
    if not (repo / ".git").exists():
        raise CandidateError(f"not a git repository: {repo}")
    if shutil.which("docker") is None:
        raise CandidateError("docker executable is required for build")

    head = verify_base_revision(repo, args.base_commit)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    token = secrets.token_hex(4)
    candidate_version = f"{timestamp.lower()}-{head[:7]}-{token}"
    backend_tag = f"homework-upload-system-backend:candidate-{candidate_version}"
    frontend_tag = f"homework-upload-system-frontend:candidate-{candidate_version}"

    if args.output_dir:
        bundle = Path(args.output_dir).resolve()
    else:
        bundle = Path("/var/tmp") / f"file-upload-candidate-{candidate_version}"
    if not bundle.is_relative_to(Path("/var/tmp")):
        raise CandidateError("candidate output must be a new private directory under /var/tmp")
    if bundle.exists():
        raise CandidateError(f"refusing to overwrite existing output: {bundle}")
    if not bundle.parent.is_dir():
        raise CandidateError(f"output parent does not exist: {bundle.parent}")
    bundle.mkdir(mode=0o700)

    work_dir = Path(tempfile.mkdtemp(prefix=f"file-upload-candidate-work-{token}-", dir="/var/tmp"))
    os.chmod(work_dir, 0o700)
    built_tags: list[str] = []
    success = False
    build_commands: list[list[str]] = []
    try:
        backend_context = work_dir / "backend"
        frontend_context = work_dir / "frontend"
        backend_files = copy_allowlisted_context(
            repo, backend_context, SOURCE_ALLOWLIST["backend"], source_prefix="backend"
        )
        frontend_files = copy_allowlisted_context(
            repo, frontend_context, SOURCE_ALLOWLIST["frontend"], source_prefix="frontend"
        )
        contexts = {
            "backend": {
                "files": [item.__dict__ for item in backend_files],
                "tree_sha256": tree_digest(backend_files, prefix="backend/"),
            },
            "frontend": {
                "files": [item.__dict__ for item in frontend_files],
                "tree_sha256": tree_digest(frontend_files, prefix="frontend/"),
            },
        }
        source_digest = hashlib.sha256(
            "".join(
                f"{name}\t{contexts[name]['tree_sha256']}\n" for name in ("backend", "frontend")
            ).encode("utf-8")
        ).hexdigest()
        config_files = fingerprint_configs(repo)

        effective_dockerfile = work_dir / "backend.candidate.Dockerfile"
        effective_bytes, backend_adaptation = effective_backend_dockerfile(
            backend_context / "Dockerfile", args.pip_index_url
        )
        write_private_file(effective_dockerfile, effective_bytes, 0o600)
        backend_info, backend_command = build_image(
            context=backend_context,
            dockerfile=effective_dockerfile,
            tag=backend_tag,
            candidate_version=candidate_version,
            base_commit=head,
            source_digest=source_digest,
        )
        built_tags.append(backend_tag)
        build_commands.append(backend_command)
        frontend_info, frontend_command = build_image(
            context=frontend_context,
            dockerfile=frontend_context / "Dockerfile",
            tag=frontend_tag,
            candidate_version=candidate_version,
            base_commit=head,
            source_digest=source_digest,
        )
        built_tags.append(frontend_tag)
        build_commands.append(frontend_command)

        backend_summary = inspect_image_summary(backend_info, "backend")
        frontend_summary = inspect_image_summary(frontend_info, "frontend")
        backend_summary["tag"] = backend_tag
        frontend_summary["tag"] = frontend_tag
        backend_summary["archive"] = ARCHIVE_NAME
        frontend_summary["archive"] = ARCHIVE_NAME
        images = [backend_summary, frontend_summary]
        for image in images:
            labels = image["labels"]
            if labels.get("com.file-upload-system.candidate.version") != candidate_version:
                raise CandidateError(f"candidate version label was not applied to {image['tag']}")
            if labels.get("org.opencontainers.image.revision") != head:
                raise CandidateError(f"base revision label was not applied to {image['tag']}")
            if labels.get("com.file-upload-system.candidate.source-sha256") != source_digest:
                raise CandidateError(f"source digest label was not applied to {image['tag']}")

        raw_archive = work_dir / "candidate-images.tar"
        docker_save = [
            "docker", "save", "--output", str(raw_archive), backend_tag, frontend_tag
        ]
        checked_command(docker_save)
        build_commands.append(docker_save)
        archive_path = bundle / ARCHIVE_NAME
        gzip_bytes(raw_archive, archive_path)
        archive_sha = sha256_file(archive_path)
        archive_size = archive_path.stat().st_size
        archive_check = validate_docker_archive(
            archive_path,
            images,
            candidate_version=candidate_version,
            base_commit=head,
            source_digest=source_digest,
        )
        archived_by_tag = {item["tag"]: item for item in archive_check["images"]}
        for image in images:
            image["config_digest"] = archived_by_tag[image["tag"]]["config_digest"]

        common_path = bundle / COMMON_OVERLAY_NAME
        multi_path = bundle / MULTI_OVERLAY_NAME
        write_private_file(common_path, common_overlay(backend_tag, frontend_tag).encode("utf-8"), 0o600)
        write_private_file(multi_path, multi_overlay(backend_tag).encode("utf-8"), 0o600)

        compose_result = validate_compose_overlays(
            repo, work_dir, backend_tag, frontend_tag, common_path, multi_path
        )

        smoke_result = run_smoke(
            backend_tag,
            frontend_tag,
            backend_summary["image_id"],
            frontend_summary["image_id"],
        )

        readme_path = bundle / PACKAGE_README_NAME
        write_private_file(
            readme_path,
            package_readme(
                candidate_version,
                backend_tag,
                frontend_tag,
                archive_sha,
                archive_size,
                backend_summary["image_id"],
                frontend_summary["image_id"],
                backend_summary["config_digest"],
                frontend_summary["config_digest"],
            ).encode("utf-8"),
            0o600,
        )
        verify_path = bundle / VERIFY_SCRIPT_NAME
        write_private_file(verify_path, verify_script().encode("utf-8"), 0o700)
        os.chmod(verify_path, 0o700)
        packaged_script = bundle / "candidate.py"
        write_private_file(packaged_script, Path(__file__).read_bytes(), 0o700)
        os.chmod(packaged_script, 0o700)
        packaged_doc = bundle / "candidate.md"
        write_private_file(packaged_doc, (repo / "docs/release/candidate.md").read_bytes(), 0o600)

        package_names = [
            ARCHIVE_NAME,
            COMMON_OVERLAY_NAME,
            MULTI_OVERLAY_NAME,
            VERIFY_SCRIPT_NAME,
            PACKAGE_README_NAME,
            "candidate.py",
            "candidate.md",
        ]
        files = package_file_metadata(bundle, package_names)
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "candidate_version": candidate_version,
            "built_at": utc_now(),
            "builder": {
                "tool": "ops/release/candidate.py",
                "python": platform.python_version(),
                "host_platform": platform.platform(),
                "build_platform": "linux/amd64",
                "docker_client": checked_command(["docker", "version", "--format", "{{.Client.Version}}"]).strip(),
                "docker_server": checked_command(["docker", "version", "--format", "{{.Server.Version}}"]).strip(),
            },
            "base_commit_requested": args.base_commit,
            "base_commit": head,
            "working_tree_dirty": bool(git_output(repo, "status", "--porcelain=v1", "--untracked-files=normal")),
            "dirty_source_included": True,
            "source_tree_sha256": source_digest,
            "contexts": contexts,
            "config_files": config_files,
            "build_adaptations": {"backend": backend_adaptation},
            "images": images,
            "archive": {
                "path": ARCHIVE_NAME,
                "sha256": archive_sha,
                "size_bytes": archive_size,
                "format": "docker-save+gzip",
            },
            "files": files,
            "compose": compose_result,
            "smoke": smoke_result,
            "commands": {"build_and_export": build_commands},
            "external_dependencies": [
                {
                    "service": "postgres",
                    "image": "postgres:16-alpine",
                    "packaged": False,
                    "required_by": "docker-compose.multi.yml",
                    "handling": "preload separately and verify; multi overlay sets pull_policy: never",
                }
            ],
            "safety": {
                "build_context": "explicit per-image allowlist",
                "dotenv_copied": False,
                "data_or_logs_copied": False,
                "production_services_accessed": False,
                "network_used_by_builder": "docker build RUN steps use host networking only for dependency retrieval; base images use Docker daemon policy; verifier is offline",
                "production_credentials_embedded": False,
                "candidate_tags_unique": True,
                "smoke_isolation": "new containers/network/loopback port/tmpfs only",
            },
            "manual_items": [
                "Obtain and compare SHA256SUMS through an independent trusted channel; checksums are not a signature.",
                "Preload the external postgres:16-alpine image separately for multi-instance deployment.",
                "Supply production secrets from the deployment secret manager, never from this package.",
                "Before production cutover, review migrations, capacity, rollback, TLS/proxy, backup, and change-window ownership.",
            ],
        }
        manifest_path = bundle / MANIFEST_NAME
        write_private_file(manifest_path, json_bytes(manifest), 0o600)
        write_checksums(bundle, package_names)
        verification = verify_bundle(bundle)
        manifest["verification"] = verification
        # Rewriting the manifest changes its own checksum, so recreate SHA256SUMS and
        # run the independent verifier once more against the final bytes.
        os.chmod(manifest_path, 0o600)
        manifest_path.unlink()
        write_private_file(manifest_path, json_bytes(manifest), 0o600)
        (bundle / CHECKSUMS_NAME).unlink()
        write_checksums(bundle, package_names)
        verification = verify_bundle(bundle)
        success = True
        result = {
            "status": "built-and-verified",
            "bundle": str(bundle),
            "candidate_version": candidate_version,
            "backend": {"tag": backend_tag, "image_id": backend_summary["image_id"]},
            "frontend": {"tag": frontend_tag, "image_id": frontend_summary["image_id"]},
            "archive": {"path": str(archive_path), "size_bytes": archive_size, "sha256": archive_sha},
            "smoke": smoke_result,
            "verification": verification,
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return result
    finally:
        if not args.keep_images:
            for tag in reversed(built_tags):
                run_command(["docker", "image", "rm", tag], capture=True)
        shutil.rmtree(work_dir, ignore_errors=True)
        if not success:
            shutil.rmtree(bundle, ignore_errors=True)


def smoke(args: argparse.Namespace) -> dict[str, Any]:
    bundle = Path(args.bundle).resolve()
    verification = verify_bundle(bundle)
    images = verification["images"]
    backend = next(item for item in images if item.get("tag", "").startswith("homework-upload-system-backend:"))
    frontend = next(item for item in images if item.get("tag", "").startswith("homework-upload-system-frontend:"))
    loaded = checked_command(["docker", "load", "--input", str(bundle / ARCHIVE_NAME)])
    print(loaded, file=sys.stderr)
    try:
        result = run_smoke(
            backend["tag"], frontend["tag"], backend["image_id"], frontend["image_id"]
        )
    finally:
        if not args.keep_images:
            run_command(["docker", "image", "rm", backend["tag"], frontend["tag"]], capture=True)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def compose_check_command(args: argparse.Namespace) -> dict[str, Any]:
    repo = Path(args.repo).resolve()
    bundle = Path(args.bundle).resolve()
    verification = verify_bundle(bundle)
    manifest = json.loads((bundle / MANIFEST_NAME).read_text(encoding="utf-8"))
    backend = _manifest_image(manifest, "backend")
    frontend = _manifest_image(manifest, "frontend")
    work_dir = Path(tempfile.mkdtemp(prefix="file-upload-compose-check-", dir="/var/tmp"))
    try:
        result = validate_compose_overlays(
            repo,
            work_dir,
            str(backend["tag"]),
            str(frontend["tag"]),
            bundle / COMMON_OVERLAY_NAME,
            bundle / MULTI_OVERLAY_NAME,
            project_name=args.project_name,
        )
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
    result["candidate_verification"] = verification["status"]
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def repackage_command(args: argparse.Namespace) -> dict[str, Any]:
    result = repackage_bundle(
        Path(args.source_bundle).resolve(),
        Path(args.output_dir).resolve(),
        Path(args.repo).resolve(),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def deliver_command(args: argparse.Namespace) -> dict[str, Any]:
    result = deliver(
        Path(args.source_bundle).resolve(),
        Path(args.output_dir).resolve(),
        Path(args.repo).resolve(),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    subparsers = root.add_subparsers(dest="command", required=True)

    build_parser = subparsers.add_parser("build", help="build a complete offline candidate package")
    build_parser.add_argument("--repo", default=".", help="repository root (default: current directory)")
    build_parser.add_argument(
        "--base-commit",
        default=DEFAULT_BASE_COMMIT,
        help=f"required HEAD base revision (default: {DEFAULT_BASE_COMMIT})",
    )
    build_parser.add_argument(
        "--output-dir",
        help="new private directory under /var/tmp; defaults to a timestamped unique path",
    )
    build_parser.add_argument(
        "--pip-index-url",
        default="https://pypi.org/simple",
        help="credential-free HTTPS pip index used only during backend image build",
    )
    build_parser.add_argument(
        "--keep-images",
        action="store_true",
        help="keep unique candidate tags in the local Docker daemon after the smoke test",
    )
    build_parser.set_defaults(handler=build)

    verify_parser = subparsers.add_parser("verify", help="offline package integrity/image verification")
    verify_parser.add_argument("--bundle", required=True, help="candidate package directory")
    verify_parser.set_defaults(handler=lambda args: print(json.dumps(verify_bundle(Path(args.bundle).resolve()), ensure_ascii=False, indent=2)))

    smoke_parser = subparsers.add_parser("smoke", help="offline-load and isolated smoke-test a verified package")
    smoke_parser.add_argument("--bundle", required=True, help="candidate package directory")
    smoke_parser.add_argument("--keep-images", action="store_true", help="keep unique candidate tags after smoke")
    smoke_parser.set_defaults(handler=smoke)

    compose_parser = subparsers.add_parser(
        "compose-check",
        help="quiet synthetic config check with one project and persistent-volume assertions",
    )
    compose_parser.add_argument("--repo", required=True, help="release repository or delivery root")
    compose_parser.add_argument("--bundle", required=True, help="verified candidate package directory")
    compose_parser.add_argument(
        "--project-name",
        default="candidate-config-check",
        help="one fixed synthetic Compose project name for both modes",
    )
    compose_parser.set_defaults(handler=compose_check_command)

    repackage_parser = subparsers.add_parser(
        "repackage",
        help="new candidate directory with corrected docs/verifier and unchanged image evidence",
    )
    repackage_parser.add_argument("--source-bundle", required=True, help="original verified candidate bundle")
    repackage_parser.add_argument("--output-dir", required=True, help="new private directory under /var/tmp")
    repackage_parser.add_argument("--repo", default=".", help="release repository root")
    repackage_parser.set_defaults(handler=repackage_command)

    deliver_parser = subparsers.add_parser(
        "deliver",
        help="build the nested candidate plus allowlisted materials, outer sums, and tar.gz",
    )
    deliver_parser.add_argument("--source-bundle", required=True, help="original verified candidate bundle")
    deliver_parser.add_argument("--output-dir", required=True, help="new private delivery directory under /var/tmp")
    deliver_parser.add_argument("--repo", default=".", help="release repository root")
    deliver_parser.set_defaults(handler=deliver_command)
    return root


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        args.handler(args)
        return 0
    except CandidateError as exc:
        print(f"candidate error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("candidate error: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
