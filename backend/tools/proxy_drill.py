#!/usr/bin/env python3
"""Isolated HTTPS/Nginx capacity and boundary drill for the upload service.

The drill copies nothing from a developer ``.env*``.  It seeds a fresh SQLite
database and LocalDisk storage under one uniquely-created ``/var/tmp`` directory,
starts an isolated Uvicorn process on a Unix socket, and runs the real ``frontend/nginx.conf``
inside the cached ``nginx:1.27-alpine`` image.  The only change to the real
Nginx server file is the backend upstream address.  A temporary TLS terminator
in the same Nginx process proxies to that unmodified HTTP server, so the request
then crosses the real proxy's buffering, timeout, logging, and 600 MiB body limit.

Default exercises:
* ten concurrent 20 MiB multipart uploads, exact application single-file limit;
* one application over-limit upload (20 MiB + 1 byte);
* one valid upload just below the multipart request limit of 600 MiB;
* one rejected upload whose multipart body is just above 600 MiB;
* SHA-256 verified downloads for every successful upload;
* failed requests must not add submissions/storage objects or leave request temp
  directories behind;
* a 1 GiB synthetic asynchronous ZIP export, streamed through TLS/Nginx, with
  response hashes, ZIP CRC, manifest closure, and source SHA-256 checks.

The one-gigabyte run can need roughly 4 GiB of work-directory space.  It refuses
to start without enough available memory/disk and deliberately uses ``/var/tmp``
rather than the commonly tmpfs-backed ``/tmp``.  Only uniquely named resources
created by this process are removed.

Example, from an isolated copy of ``backend/``::

    python tools/proxy_drill.py --confirm-1gib

Evidence is sanitized: no account, password, token, cookie, Authorization header,
request body, storage key, database row, private key, or complete filesystem path
is written to the report.  Use ``--keep-work-dir`` only for local troubleshooting;
the retained work directory itself is not suitable as a review report.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import io
import json
import math
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import traceback
import time
import uuid
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import httpx

MiB = 1024 * 1024
GIB = 1024 * MiB
APP_CONCURRENCY = 10
APP_FILE_MIB = 20
NGINX_LIMIT_MIB = 600
NGINX_LIMIT_BYTES = NGINX_LIMIT_MIB * MiB
# Multipart headers consume part of Nginx's request-body limit.  Keep a small
# reserve so the valid side remains below 600 MiB after headers are added.
NGINX_VALID_FILE_BYTES = NGINX_LIMIT_BYTES - 64 * 1024
PACKAGE_MIB = 1024
DEFAULT_EXPORT_MAX_MIB = 1024
PACKAGE_EXPORT_MAX_MIB = 1124
EXPECTED_NGINX_IMAGE = "nginx:1.27-alpine"
SERVER_READY_SECONDS = 30.0
EXPORT_SETTLE_SECONDS = 1800.0
PROXY_SAMPLE_LIMIT = 80

_BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(_BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(_BACKEND_ROOT))


# --------------------------------------------------------------------------- #
# Small, directly-testable helpers                                             #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class DrillSizes:
    app_concurrency: int = APP_CONCURRENCY
    app_file_bytes: int = APP_FILE_MIB * MiB
    nginx_valid_file_bytes: int = NGINX_VALID_FILE_BYTES
    nginx_reject_file_bytes: int = NGINX_LIMIT_BYTES
    package_bytes: int = PACKAGE_MIB * MiB


def _percentile(values: list[float], fraction: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    index = max(0.0, min(1.0, fraction)) * (len(ordered) - 1)
    lower = math.floor(index)
    upper = math.ceil(index)
    if lower == upper:
        return round(ordered[lower], 3)
    interpolated = ordered[lower] + (ordered[upper] - ordered[lower]) * (index - lower)
    return round(interpolated, 3)


def _latency_summary(values: list[float]) -> dict[str, Any]:
    return {
        "count": len(values),
        "p50Ms": _percentile(values, 0.50),
        "p95Ms": _percentile(values, 0.95),
        "p99Ms": _percentile(values, 0.99),
        "maxMs": round(max(values), 3) if values else None,
        "meanMs": round(sum(values) / len(values), 3) if values else None,
    }


def _replace_upstream_only(original: str, backend_upstream: str) -> str:
    """Render the real config with exactly one backend-upstream replacement."""

    needle = "server backend:8000;"
    count = original.count(needle)
    if count != 1:
        raise ValueError(f"expected exactly one {needle!r} in frontend/nginx.conf, found {count}")
    return original.replace(needle, f"server {backend_upstream};", 1)


def _tls_wrapper_config() -> str:
    """TLS front door; body and buffering limits are disabled only here.

    The wrapped, real proxy remains the authority for its documented 600 MiB
    request-body boundary.  This prevents the test certificate layer from
    accidentally becoming the first boundary.
    """

    return r'''# Generated only inside the isolated container mount.
log_format tls_proxy escape=json '{"event":"nginx_tls_request","requestId":"$request_id","method":"$request_method","status":$status,"responseBytes":$body_bytes_sent,"durationSeconds":$request_time,"upstreamStatus":"$upstream_status","upstreamSeconds":"$upstream_response_time"}';
server {
    listen 8443 ssl;
    server_name _;
    ssl_certificate /etc/nginx/proxy-drill-cert/server.crt;
    ssl_certificate_key /etc/nginx/proxy-drill-cert/server.key;
    ssl_protocols TLSv1.2 TLSv1.3;
    access_log /dev/stdout tls_proxy;
    client_max_body_size 0;
    client_body_timeout 1800s;
    send_timeout 1800s;
    location / {
        proxy_pass http://127.0.0.1:80;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Request-ID $request_id;
        proxy_set_header Connection "";
        proxy_connect_timeout 10s;
        proxy_send_timeout 1800s;
        proxy_read_timeout 1800s;
        proxy_request_buffering off;
        proxy_buffering off;
    }
}
'''


class SyntheticFile:
    """Seekable, allocation-bounded multipart source.

    The payload is a repeated random block, which is incompressible within the
    DEFLATE window when used for the export fixture.  ``read`` never allocates
    the whole file, so a 600 MiB request does not become a 600 MiB Python buffer.
    """

    def __init__(self, size: int, block: bytes) -> None:
        if size <= 0 or not block:
            raise ValueError("synthetic payload must have positive size and block")
        self.size = int(size)
        self._block = bytes(block)
        self._position = 0

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            position = offset
        elif whence == io.SEEK_CUR:
            position = self._position + offset
        elif whence == io.SEEK_END:
            position = self.size + offset
        else:
            raise ValueError("unsupported whence")
        if position < 0:
            raise ValueError("negative seek position")
        self._position = min(position, self.size)
        return self._position

    def read(self, amount: int = -1) -> bytes:
        remaining = self.size - self._position
        if remaining <= 0:
            return b""
        if amount is None or amount < 0:
            amount = min(remaining, MiB)
        amount = min(int(amount), remaining)
        if amount <= 0:
            return b""
        block_len = len(self._block)
        offset = self._position % block_len
        first = min(amount, block_len - offset)
        pieces = [self._block[offset : offset + first]]
        left = amount - first
        while left:
            take = min(left, block_len)
            pieces.append(self._block[:take])
            left -= take
        self._position += amount
        return b"".join(pieces)

    def close(self) -> None:
        return None


def _synthetic_sha256(size: int, block: bytes) -> str:
    digest = hashlib.sha256()
    remaining = size
    while remaining:
        take = min(remaining, len(block))
        digest.update(block[:take])
        remaining -= take
    return digest.hexdigest()


def _read_meminfo() -> dict[str, int]:
    wanted = {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}
    values: dict[str, int] = {}
    try:
        with open("/proc/meminfo", "r", encoding="ascii") as source:
            for line in source:
                key, _, rest = line.partition(":")
                if key in wanted:
                    values[key] = int(rest.strip().split()[0]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return values


def _directory_bytes(path: Path) -> int:
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for filename in files:
                try:
                    total += os.path.getsize(os.path.join(root, filename))
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _process_rss_bytes(pid: Optional[int]) -> Optional[int]:
    if pid is None:
        return None
    try:
        with open(f"/proc/{pid}/status", "r", encoding="ascii") as source:
            for line in source:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


class ResourceMonitor:
    def __init__(
        self,
        work_dir: Path,
        *,
        backend_pid: Optional[int] = None,
        interval_seconds: float = 0.20,
    ) -> None:
        self.work_dir = work_dir
        self.backend_pid = backend_pid
        self.interval_seconds = interval_seconds
        self.peak_tool_rss = _process_rss_bytes(os.getpid()) or 0
        self.peak_backend_rss = _process_rss_bytes(backend_pid) or 0
        self.peak_work_dir = _directory_bytes(work_dir)
        self.min_available_memory = _read_meminfo().get("MemAvailable", 0)
        self.min_free_disk = self._free_disk()
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="proxy-drill-resource-monitor", daemon=True
        )

    def _free_disk(self) -> int:
        try:
            stat = os.statvfs(self.work_dir)
            return int(stat.f_bavail) * int(stat.f_frsize)
        except OSError:
            return 0

    def __enter__(self) -> "ResourceMonitor":
        self._thread.start()
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _traceback: Any) -> None:
        self._stop.set()
        self._thread.join(timeout=3)
        self._sample()
        if self.backend_pid is not None:
            self.backend_pid = None

    def _sample(self) -> None:
        self.peak_tool_rss = max(
            self.peak_tool_rss, _process_rss_bytes(os.getpid()) or 0
        )
        backend = _process_rss_bytes(self.backend_pid)
        if backend:
            self.peak_backend_rss = max(self.peak_backend_rss, backend)
        self.peak_work_dir = max(self.peak_work_dir, _directory_bytes(self.work_dir))
        available = _read_meminfo().get("MemAvailable", 0)
        if available:
            self.min_available_memory = min(self.min_available_memory, available)
        free_disk = self._free_disk()
        if free_disk:
            self.min_free_disk = min(self.min_free_disk, free_disk)

    def _run(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            self._sample()


def _preflight(sizes: DrillSizes) -> dict[str, Any]:
    memory = _read_meminfo()
    stat = os.statvfs("/var/tmp")
    free_disk = int(stat.f_bavail) * int(stat.f_frsize)
    # Peak includes source + artifact + downloaded ZIP, boundary object, uploads,
    # SQLite, and temporary files.  Keep a conservative margin for other work.
    required_memory = 3 * GIB
    required_disk = 8 * GIB
    result = {
        "cpuCount": os.cpu_count() or 1,
        "availableMemoryMiB": round(memory.get("MemAvailable", 0) / MiB, 1),
        "availableVarTmpMiB": round(free_disk / MiB, 1),
        "requiredMemoryMiB": required_memory // MiB,
        "requiredVarTmpMiB": required_disk // MiB,
        "estimatedPeakWorkDirMiB": round(
            (
                sizes.app_concurrency * sizes.app_file_bytes
                + sizes.nginx_valid_file_bytes * 2
                + sizes.package_bytes * 3
            )
            / MiB,
            1,
        ),
        "tmpfsUsedForPayload": False,
    }
    if memory.get("MemAvailable", 0) < required_memory:
        raise RuntimeError("insufficient available memory for the isolated drill")
    if free_disk < required_disk:
        raise RuntimeError("insufficient /var/tmp space for the isolated drill")
    return result


# --------------------------------------------------------------------------- #
# Isolation, synthetic data and process lifecycle                             #
# --------------------------------------------------------------------------- #


def _copy_isolated_sources(work_dir: Path) -> tuple[Path, Path]:
    """Copy only the runtime source needed by this drill into its temp root."""

    destination = work_dir / "isolated"
    backend_destination = destination / "backend"
    frontend_destination = destination / "frontend"
    backend_destination.mkdir(parents=True, exist_ok=False)
    frontend_destination.mkdir(parents=True, exist_ok=False)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", ".env", ".env.*")
    shutil.copytree(_BACKEND_ROOT / "app", backend_destination / "app", ignore=ignore)
    shutil.copytree(_BACKEND_ROOT / "tools", backend_destination / "tools", ignore=ignore)
    shutil.copy2(_BACKEND_ROOT / "pyproject.toml", backend_destination / "pyproject.toml")
    nginx_source = _BACKEND_ROOT.parent / "frontend" / "nginx.conf"
    if not nginx_source.is_file():
        raise RuntimeError("frontend/nginx.conf is unavailable for the isolated copy")
    shutil.copy2(nginx_source, frontend_destination / "nginx.conf")
    return backend_destination, frontend_destination / "nginx.conf"


def _isolated_environment(
    work_dir: Path, backend_root: Path, export_max_mib: int
) -> dict[str, str]:
    auth_secret = secrets.token_urlsafe(48)
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONPATH": str(backend_root),
        "PYTHONUNBUFFERED": "1",
        "TMPDIR": str(work_dir / "tmp"),
        "TMP": str(work_dir / "tmp"),
        "TEMP": str(work_dir / "tmp"),
        "HOME": str(work_dir / "home"),
        "DATABASE_URL": f"sqlite+pysqlite:///{work_dir / 'drill.db'}",
        "STORAGE_BACKEND": "local",
        "STORAGE_DIR": str(work_dir / "storage"),
        "UPLOAD_TEMP_DIR": str(work_dir / "upload-tmp"),
        "EXPORT_TEMP_DIR": str(work_dir / "export-tmp"),
        "EXPORT_JOB_DIR": str(work_dir / "export-jobs"),
        "AUTH_SECRET_KEY": auth_secret,
        "APP_ENV": "test",
        "ENVIRONMENT": "test",
        "SUBMISSION_MAX_FILES": "10",
        "SUBMISSION_MAX_TOTAL_MB": "550",
        "SUBMISSION_MAX_REQUEST_MB": "600",
        "SUBMISSION_CHUNK_SIZE_MB": "1",
        "STORAGE_TIMEOUT_SECONDS": "300",
        "STORAGE_IO_CONCURRENCY": "4",
        "EXPORT_MAX_MB": str(export_max_mib),
        "EXPORT_TIMEOUT_SECONDS": "1800",
        "EXPORT_CHUNK_SIZE_MB": "1",
        "EXPORT_JOB_INLINE_WORKER": "true",
        "EXPORT_JOB_INLINE_CONCURRENCY": "1",
        "EXPORT_JOB_MAX_ATTEMPTS": "1",
        "EXPORT_JOB_DISK_RESERVE_MB": "64",
        "EXPORT_JOB_CLEANUP_INTERVAL_SECONDS": "3600",
        "SMTP_HOST": "127.0.0.1",
        "SMTP_PORT": "1",
        "SMTP_TLS": "none",
        "SMTP_USE_TLS": "false",
        "SMTP_TIMEOUT_SECONDS": "1",
        "SMTP_MAX_RETRIES": "0",
        "TELEMETRY_LOG_REQUESTS": "false",
        "TELEMETRY_LOOP_INTERVAL_SECONDS": "0.1",
        "AUTH_LEGACY_JWT_COMPAT": "false",
    }


def _activate_isolation(
    work_dir: Path, backend_root: Path, export_max_mib: int
) -> dict[str, str]:
    for directory in (
        "tmp",
        "home",
        "run",
        "storage",
        "upload-tmp",
        "export-tmp",
        "export-jobs",
        "nginx",
        "nginx/cert",
    ):
        (work_dir / directory).mkdir(parents=True, exist_ok=True)
    env = _isolated_environment(work_dir, backend_root, export_max_mib)
    os.environ.clear()
    os.environ.update(env)
    tempfile.tempdir = str(work_dir / "tmp")
    sys.path.insert(0, str(backend_root))

    # app.config resolves ENV_PATH before dotenv is called.  The copied backend
    # contains no .env, but point it explicitly at a non-existent file as a
    # defense in depth against a future loader change.
    import app.config as app_config

    app_config.ENV_PATH = str(work_dir / "__proxy_drill_no_dotenv__")
    return env


@dataclass(frozen=True)
class SyntheticFixture:
    admin_id: str
    teacher_id: str
    normal_assignment_id: str
    boundary_assignment_id: str
    package_assignment_id: str
    school: str
    students: tuple[dict[str, str], ...]


def _seed_fixture(work_dir: Path, password: str) -> dict[str, Any]:
    from app.db import create_all, create_db_engine, create_session_factory
    from app.models import Assignment, Class, Course, User
    from app.repository import Repository
    from app.services.password_service import hash_password

    engine = create_db_engine(f"sqlite+pysqlite:///{work_dir / 'drill.db'}")
    create_all(engine)
    factory = create_session_factory(engine)
    session = factory()
    repo = Repository(session)
    password_hash = hash_password(password)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    deadline = now + timedelta(days=30)
    school = "代理演练合成大学"

    with repo.transaction():
        admin = User(
            id=uuid.uuid4().hex,
            role="admin",
            account="proxy-admin-synthetic",
            name="合成管理员",
            email="proxy-admin@example.invalid",
            password=password_hash,
            email_verified=True,
            created_at=now,
        )
        teacher = User(
            id=uuid.uuid4().hex,
            role="teacher",
            account="proxy-teacher-synthetic",
            name="合成教师",
            email="proxy-teacher@example.invalid",
            password=password_hash,
            email_verified=True,
            created_at=now,
        )
        session.add_all([admin, teacher])
        session.flush()

        clazz = Class(
            id=uuid.uuid4().hex,
            school=school,
            grade="2026",
            major="代理验证",
            teacher_id=teacher.id,
            created_at=now,
        )
        session.add(clazz)
        session.flush()
        course = Course(
            id=uuid.uuid4().hex,
            semester="2026 秋",
            name="代理演练课程",
            class_id=clazz.id,
            teacher_id=teacher.id,
            created_at=now,
        )
        session.add(course)
        session.flush()

        normal = Assignment(
            id=uuid.uuid4().hex,
            title="20MiB 单件边界",
            content="仅合成数据",
            course_id=course.id,
            allowed_extensions=[".pdf"],
            max_file_size_mb=APP_FILE_MIB,
            deadline=deadline,
            created_at=now,
        )
        boundary = Assignment(
            id=uuid.uuid4().hex,
            title="600MiB 请求边界",
            content="仅合成数据",
            course_id=course.id,
            allowed_extensions=[".pdf"],
            max_file_size_mb=NGINX_LIMIT_MIB,
            deadline=deadline,
            created_at=now,
        )
        package = Assignment(
            id=uuid.uuid4().hex,
            title="1GiB 导出边界",
            content="仅合成数据",
            course_id=course.id,
            allowed_extensions=[".pdf"],
            max_file_size_mb=PACKAGE_MIB,
            deadline=deadline,
            created_at=now,
        )
        session.add_all([normal, boundary, package])
        session.flush()

        students: list[dict[str, str]] = []
        for index in range(APP_CONCURRENCY + 2):
            student_id = f"P{index:03d}"
            user = User(
                id=uuid.uuid4().hex,
                role="student",
                account=student_id,
                name=f"合成学生{index:03d}",
                email=f"proxy-{index:03d}@example.invalid",
                password=password_hash,
                email_verified=True,
                student_id=student_id,
                class_id=clazz.id,
                created_at=now,
            )
            session.add(user)
            session.flush()
            students.append(
                {
                    "id": user.id,
                    "student_id": student_id,
                    "school": school,
                }
            )

    session.close()
    fixture = SyntheticFixture(
        admin_id=admin.id,
        teacher_id=teacher.id,
        normal_assignment_id=normal.id,
        boundary_assignment_id=boundary.id,
        package_assignment_id=package.id,
        school=school,
        students=tuple(students),
    )
    return {"fixture": fixture, "engine": engine, "factory": factory}


def _login_staff(factory: Any, account: str, password: str) -> str:
    from app.repository import Repository
    from app.services.auth_service import AuthService

    with factory() as session:
        result = AuthService(Repository(session)).login(
            account, password, datetime.now(timezone.utc)
        )
        if not result.ok or not result.token:
            raise RuntimeError("synthetic staff login failed")
        return result.token


def _login_student(
    factory: Any, school: str, student_id: str, password: str
) -> str:
    from app.repository import Repository
    from app.services.auth_service import AuthService

    with factory() as session:
        result = AuthService(Repository(session)).login_student(
            school, student_id, password, datetime.now(timezone.utc)
        )
        if not result.ok or not result.token:
            raise RuntimeError("synthetic student login failed")
        return result.token


def _start_backend(
    work_dir: Path, backend_root: Path, env: dict[str, str]
) -> tuple[subprocess.Popen[bytes], Path]:
    # A Unix socket keeps the application from opening any TCP port at all and
    # still lets the isolated Nginx container connect without host networking.
    socket_path = work_dir / "run" / "backend.sock"
    socket_path.unlink(missing_ok=True)
    command = [
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--uds",
        str(socket_path),
        "--log-level",
        "warning",
        "--no-access-log",
        "--timeout-keep-alive",
        "65",
    ]
    backend = subprocess.Popen(
        command,
        cwd=str(backend_root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + SERVER_READY_SECONDS
    transport = httpx.HTTPTransport(uds=str(socket_path), trust_env=False)
    with httpx.Client(transport=transport, timeout=1.0) as client:
        while time.monotonic() < deadline:
            if backend.poll() is not None:
                raise RuntimeError("isolated Uvicorn exited before readiness")
            if socket_path.exists():
                try:
                    socket_path.chmod(0o666)
                    if client.get("http://localhost/health").status_code == 200:
                        return backend, socket_path
                except (httpx.HTTPError, OSError):
                    pass
            time.sleep(0.05)
    _stop_process(backend)
    raise RuntimeError("isolated Uvicorn did not become ready")


def _stop_process(process: Optional[subprocess.Popen[Any]]) -> None:
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def _run_command(
    command: list[str], *, check: bool = True, timeout: float = 60.0
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        check=check,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        env=os.environ.copy(),
    )


def _generate_certificates(cert_dir: Path) -> dict[str, Any]:
    ca_key = cert_dir / "ca.key"
    ca_crt = cert_dir / "ca.crt"
    server_key = cert_dir / "server.key"
    server_csr = cert_dir / "server.csr"
    server_crt = cert_dir / "server.crt"
    extension = cert_dir / "server.ext"
    extension.write_text(
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectAltName=DNS:localhost,IP:127.0.0.1\n",
        encoding="ascii",
    )
    _run_command(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-sha256",
            "-days",
            "2",
            "-keyout",
            str(ca_key),
            "-out",
            str(ca_crt),
            "-subj",
            "/CN=Proxy Drill Temporary Test CA",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
        ]
    )
    _run_command(
        [
            "openssl",
            "req",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-sha256",
            "-keyout",
            str(server_key),
            "-out",
            str(server_csr),
            "-subj",
            "/CN=127.0.0.1",
        ]
    )
    _run_command(
        [
            "openssl",
            "x509",
            "-req",
            "-in",
            str(server_csr),
            "-CA",
            str(ca_crt),
            "-CAkey",
            str(ca_key),
            "-CAcreateserial",
            "-days",
            "2",
            "-sha256",
            "-extfile",
            str(extension),
            "-out",
            str(server_crt),
        ]
    )
    ca_key.unlink(missing_ok=True)
    server_csr.unlink(missing_ok=True)
    ca_crt.chmod(0o644)
    server_key.chmod(0o600)
    server_crt.chmod(0o644)
    fingerprint = _run_command(
        ["openssl", "x509", "-in", str(ca_crt), "-noout", "-fingerprint", "-sha256"]
    ).stdout.strip().split("=", 1)[-1]
    return {
        "caCert": ca_crt,
        "serverCert": server_crt,
        "serverKey": server_key,
        "caFingerprintSha256": fingerprint,
    }


def _docker_image_id(image: str) -> str:
    inspected = _run_command(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image], check=False
    )
    if inspected.returncode != 0:
        raise RuntimeError(
            "required cached Nginx image is unavailable; this tool does not pull implicitly"
        )
    return inspected.stdout.strip()


def _start_nginx(
    work_dir: Path,
    backend_socket: Path,
    *,
    config_path: Path,
    image: str,
    expected_image_id: str,
    run_id: str,
) -> dict[str, Any]:
    nginx_dir = work_dir / "nginx"
    cert = _generate_certificates(nginx_dir / "cert")
    source_config = config_path.read_text(encoding="utf-8")
    rendered = _replace_upstream_only(
        source_config, "unix:/run/proxy-drill/backend.sock"
    )
    if rendered == source_config:
        raise RuntimeError("real Nginx config was not changed at its test upstream")
    rendered_path = nginx_dir / "default.conf"
    rendered_path.write_text(rendered, encoding="utf-8")
    wrapper_path = nginx_dir / "00-tls.conf"
    wrapper_path.write_text(_tls_wrapper_config(), encoding="utf-8")

    short_id = run_id[:12]
    container_name = f"file-upload-proxy-drill-{short_id}"
    project = f"file-upload-proxy-drill-{short_id}"
    labels = [
        "--label",
        f"io.orca.proxy-drill.project={project}",
        "--label",
        f"io.orca.proxy-drill.run={run_id}",
        "--label",
        "io.orca.proxy-drill.managed=true",
    ]
    command = [
        "docker",
        "run",
        "-d",
        "--name",
        container_name,
        *labels,
        "-p",
        "127.0.0.1::8443",
        "-v",
        f"{rendered_path}:/etc/nginx/conf.d/default.conf:ro",
        "-v",
        f"{wrapper_path}:/etc/nginx/conf.d/00-tls.conf:ro",
        "-v",
        f"{nginx_dir / 'cert'}:/etc/nginx/proxy-drill-cert:ro",
        "-v",
        f"{backend_socket.parent}:/run/proxy-drill:ro",
        image,
    ]
    run = _run_command(command, check=False, timeout=120)
    if run.returncode != 0:
        raise RuntimeError("isolated Nginx container could not start")
    container_id = run.stdout.strip()
    port_result = _run_command(
        ["docker", "port", container_name, "8443/tcp"], check=False
    )
    match = re.search(r"127\.0\.0\.1:(\d+)", port_result.stdout)
    if port_result.returncode != 0 or not match:
        _run_command(["docker", "rm", "-f", container_name], check=False)
        raise RuntimeError("Nginx did not publish a loopback-only TLS port")
    tls_port = int(match.group(1))
    base_url = f"https://127.0.0.1:{tls_port}"
    with httpx.Client(
        verify=str(cert["caCert"]), timeout=2.0, trust_env=False
    ) as client:
        deadline = time.monotonic() + SERVER_READY_SECONDS
        while time.monotonic() < deadline:
            status = _run_command(
                ["docker", "inspect", "-f", "{{.State.Running}}", container_name],
                check=False,
            )
            if status.stdout.strip() != "true":
                break
            try:
                response = client.get(f"{base_url}/api/health")
                if response.status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        else:
            response = None
        if "response" not in locals() or response is None or response.status_code != 200:
            _run_command(["docker", "rm", "-f", container_name], check=False)
            raise RuntimeError("Nginx TLS endpoint did not become ready")

    version_result = _run_command(
        ["docker", "exec", container_name, "nginx", "-v"], check=False
    )
    version_text = (version_result.stderr or version_result.stdout).strip()
    inspect_json = _run_command(
        ["docker", "inspect", container_name], check=True
    ).stdout
    inspected = json.loads(inspect_json)[0]
    actual_image_id = str(inspected.get("Image", ""))
    if actual_image_id != expected_image_id:
        _run_command(["docker", "rm", "-f", container_name], check=False)
        raise RuntimeError("Nginx container image ID differs from the inspected cached image")
    ports = inspected.get("NetworkSettings", {}).get("Ports", {}).get("8443/tcp", [])
    if not ports or any(item.get("HostIp") != "127.0.0.1" for item in ports):
        _run_command(["docker", "rm", "-f", container_name], check=False)
        raise RuntimeError("Nginx published port is not loopback-only")
    return {
        "containerName": container_name,
        "containerId": container_id,
        "projectLabel": project,
        "baseUrl": base_url,
        "tlsPort": tls_port,
        "image": image,
        "imageId": actual_image_id,
        "nginxVersion": version_text,
        "sourceConfigSha256": hashlib.sha256(source_config.encode("utf-8")).hexdigest(),
        "renderedConfigSha256": hashlib.sha256(rendered.encode("utf-8")).hexdigest(),
        "upstreamReplacements": 1,
        "caFingerprintSha256": cert["caFingerprintSha256"],
        "caCertPath": str(cert["caCert"]),
        "publishedBinding": ports[0].get("HostIp") + ":" + ports[0].get("HostPort"),
    }


def _stop_nginx(container_name: Optional[str]) -> None:
    if not container_name:
        return
    _run_command(["docker", "rm", "-f", container_name], check=False, timeout=60)


# --------------------------------------------------------------------------- #
# HTTP observation and upload/download checks                                 #
# --------------------------------------------------------------------------- #


@dataclass
class ObservedResponse:
    status: int
    contentType: str
    server: str
    requestIdPresent: bool
    responseBytes: int
    errorCode: Optional[str]
    appJson: bool
    requestContentLength: Optional[int]
    elapsedMs: float


def _observe(response: httpx.Response, elapsed: float, body: bytes) -> ObservedResponse:
    error_code: Optional[str] = None
    app_json = False
    try:
        payload = json.loads(body)
        if isinstance(payload, dict):
            app_json = True
            detail = payload.get("detail")
            if isinstance(detail, dict) and isinstance(detail.get("error_code"), str):
                error_code = detail["error_code"]
    except (ValueError, UnicodeDecodeError):
        app_json = False
    raw_content_length = response.request.headers.get("content-length")
    try:
        request_content_length = int(raw_content_length) if raw_content_length else None
    except ValueError:
        request_content_length = None
    return ObservedResponse(
        status=response.status_code,
        contentType=response.headers.get("content-type", ""),
        server=response.headers.get("server", ""),
        requestIdPresent=bool(response.headers.get("x-request-id")),
        responseBytes=len(body),
        errorCode=error_code,
        appJson=app_json,
        requestContentLength=request_content_length,
        elapsedMs=round(elapsed, 3),
    )


def _db_submission_ids(factory: Any, assignment_id: str) -> list[str]:
    from app.repository import Repository

    with factory() as session:
        return [item.id for item in Repository(session).list_submissions(assignment_id=assignment_id)]


def _storage_regular_file_count(storage_dir: Path) -> int:
    return sum(
        1
        for root, _dirs, files in os.walk(storage_dir)
        for filename in files
        if not filename.startswith(".upload-")
    )


def _request_temp_dirs(upload_tmp: Path) -> int:
    return sum(1 for item in upload_tmp.glob("submission-upload-*") if item.is_dir())


def _nginx_temp_file_count(container_name: str) -> Optional[int]:
    command = [
        "docker",
        "exec",
        container_name,
        "sh",
        "-c",
        "find /var/cache/nginx/client_temp /var/cache/nginx/proxy_temp -type f 2>/dev/null | wc -l",
    ]
    result = _run_command(command, check=False, timeout=20)
    if result.returncode != 0:
        return None
    try:
        return int(result.stdout.strip())
    except ValueError:
        return None


def _upload_once(
    base_url: str,
    ca_path: str,
    token: str,
    assignment_id: str,
    *,
    filename: str,
    size: int,
    block: bytes,
    timeout_seconds: float,
) -> tuple[ObservedResponse, dict[str, Any]]:
    source = SyntheticFile(size, block)
    started = time.perf_counter()
    with httpx.Client(
        verify=ca_path,
        timeout=timeout_seconds,
        trust_env=False,
        limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
    ) as client:
        response = client.post(
            f"{base_url}/api/assignments/{assignment_id}/submissions",
            headers={"Authorization": f"Bearer {token}"},
            files={"files": (filename, source, "application/pdf")},
            data={
                "comment": "合成代理演练",
                "operationId": f"proxy-drill-{uuid.uuid4().hex}",
            },
        )
    elapsed = (time.perf_counter() - started) * 1000
    body = response.content
    observed = _observe(response, elapsed, body)
    payload: dict[str, Any] = {}
    if observed.appJson:
        try:
            payload = response.json()
        except ValueError:
            payload = {}
    return observed, payload


def _download_submission(
    base_url: str,
    ca_path: str,
    token: str,
    submission_id: str,
    storage_id: str,
    *,
    expected_size: int,
    expected_sha256: str,
    timeout_seconds: float,
) -> dict[str, Any]:
    digest = hashlib.sha256()
    downloaded = 0
    started = time.perf_counter()
    with httpx.Client(
        verify=ca_path,
        timeout=timeout_seconds,
        trust_env=False,
        limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
    ) as client:
        with client.stream(
            "GET",
            f"{base_url}/api/submissions/{submission_id}/file",
            params={"storageId": storage_id},
            headers={"Authorization": f"Bearer {token}"},
        ) as response:
            status = response.status_code
            headers = dict(response.headers)
            if status == 200:
                for chunk in response.iter_bytes(1024 * 1024):
                    downloaded += len(chunk)
                    digest.update(chunk)
    elapsed = (time.perf_counter() - started) * 1000
    actual_sha256 = digest.hexdigest()
    if status != 200:
        raise RuntimeError("verified submission download returned a non-200 status")
    if downloaded != expected_size or actual_sha256 != expected_sha256:
        raise RuntimeError("submission download bytes or SHA-256 differ from upload receipt")
    content_length = headers.get("content-length")
    if content_length is not None and int(content_length) != downloaded:
        raise RuntimeError("submission download Content-Length differs from streamed bytes")
    return {
        "status": status,
        "bytes": downloaded,
        "sha256": actual_sha256,
        "contentLength": int(content_length) if content_length is not None else None,
        "requestIdPresent": bool(headers.get("x-request-id")),
        "server": headers.get("server", ""),
        "elapsedMs": round(elapsed, 3),
        "throughputMiBPerSecond": round(downloaded / MiB / max(elapsed / 1000.0, 0.001), 3),
    }


def _run_concurrent_uploads(
    base_url: str,
    ca_path: str,
    factory: Any,
    fixture: SyntheticFixture,
    tokens: list[str],
) -> dict[str, Any]:
    fixture_len = len(tokens)
    blocks = [os.urandom(MiB) for _ in range(fixture_len)]
    expected_hashes = [_synthetic_sha256(APP_FILE_MIB * MiB, block) for block in blocks]
    barrier = threading.Barrier(fixture_len)
    results: list[tuple[int, ObservedResponse, dict[str, Any], float]] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        barrier.wait()
        started = time.perf_counter()
        observed, payload = _upload_once(
            base_url,
            ca_path,
            tokens[index],
            fixture.normal_assignment_id,
            filename=f"concurrent-{index:02d}.pdf",
            size=APP_FILE_MIB * MiB,
            block=blocks[index],
            timeout_seconds=300,
        )
        elapsed = (time.perf_counter() - started) * 1000
        with lock:
            results.append((index, observed, payload, elapsed))

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=fixture_len, thread_name_prefix="proxy-drill-upload"
    ) as executor:
        futures = [executor.submit(worker, index) for index in range(fixture_len)]
        for future in futures:
            future.result()
    if any(item[1].status != 200 for item in results):
        raise RuntimeError("concurrent exact-limit upload returned a non-200 status")
    if any(item[2].get("totalSize") != APP_FILE_MIB * MiB for item in results):
        raise RuntimeError("concurrent exact-limit upload receipt has an unexpected size")

    submissions = _db_submission_ids(factory, fixture.normal_assignment_id)
    if len(submissions) != fixture_len:
        raise RuntimeError("concurrent upload did not persist one submission per student")

    downloads: list[dict[str, Any]] = []
    by_index: dict[int, dict[str, Any]] = {}
    for index, _observed, payload, _elapsed in results:
        files = payload.get("files")
        if not isinstance(files, list) or len(files) != 1:
            raise RuntimeError("concurrent upload receipt has no single file entry")
        metadata = files[0]
        if metadata.get("sha256") != expected_hashes[index]:
            raise RuntimeError("concurrent upload receipt SHA-256 differs from sent bytes")
        by_index[index] = {
            "submissionId": payload["id"],
            "storageId": metadata["storageId"],
            "receiptSha256": metadata["sha256"],
            "response": asdict(_observed),
        }

    for index, payload, _ in sorted(
        ((i, p, e) for i, _o, p, e in results), key=lambda item: item[0]
    ):
        item = by_index[index]
        download = _download_submission(
            base_url,
            ca_path,
            tokens[index],
            item["submissionId"],
            item["storageId"],
            expected_size=APP_FILE_MIB * MiB,
            expected_sha256=expected_hashes[index],
            timeout_seconds=300,
        )
        downloads.append(download)
    latencies = [item[1].elapsedMs for item in results]
    return {
        "concurrency": fixture_len,
        "bytesPerFile": APP_FILE_MIB * MiB,
        "uploadTotalBytes": fixture_len * APP_FILE_MIB * MiB,
        "uploadSuccess": sum(item[1].status == 200 for item in results),
        "uploadLatency": _latency_summary(latencies),
        "maxResponseBytes": max(item[1].responseBytes for item in results),
        "allReceiptSha256Matched": True,
        "downloadsVerified": len(downloads),
        "downloadTotalBytes": sum(item["bytes"] for item in downloads),
        "allDownloadSha256Matched": True,
        "downloadLatency": _latency_summary([item["elapsedMs"] for item in downloads]),
        "downloadThroughputMiBPerSecondP50": _percentile(
            [item["throughputMiBPerSecond"] for item in downloads], 0.50
        ),
        "allDownloadsContentLengthMatched": all(
            item["contentLength"] in (None, item["bytes"]) for item in downloads
        ),
    }


def _failure_no_side_effects(
    factory: Any,
    assignment_id: str,
    storage_dir: Path,
    upload_tmp: Path,
    container_name: str,
) -> dict[str, Any]:
    return {
        "submissionsAfter": len(_db_submission_ids(factory, assignment_id)),
        "storageFilesAfter": _storage_regular_file_count(storage_dir),
        "requestTempDirsAfter": _request_temp_dirs(upload_tmp),
        "nginxClientAndProxyTempFilesAfter": _nginx_temp_file_count(container_name),
    }


def _run_application_overlimit(
    base_url: str,
    ca_path: str,
    factory: Any,
    fixture: SyntheticFixture,
    token: str,
    work_dir: Path,
    nginx_container: str,
) -> dict[str, Any]:
    assignment_id = fixture.normal_assignment_id
    before_submissions = len(_db_submission_ids(factory, assignment_id))
    before_storage = _storage_regular_file_count(work_dir / "storage")
    started = time.perf_counter()
    observed, _payload = _upload_once(
        base_url,
        ca_path,
        token,
        assignment_id,
        filename="application-over-limit.pdf",
        size=APP_FILE_MIB * MiB + 1,
        block=os.urandom(MiB),
        timeout_seconds=300,
    )
    elapsed = round((time.perf_counter() - started) * 1000, 3)
    after = _failure_no_side_effects(
        factory,
        assignment_id,
        work_dir / "storage",
        work_dir / "upload-tmp",
        nginx_container,
    )
    if observed.status != 413 or observed.errorCode != "FILE_TOO_LARGE" or not observed.appJson:
        raise RuntimeError("application single-file over-limit did not return JSON 413 FILE_TOO_LARGE")
    if after["submissionsAfter"] != before_submissions:
        raise RuntimeError("application over-limit changed the submission count")
    if after["storageFilesAfter"] != before_storage:
        raise RuntimeError("application over-limit added a storage object")
    if after["requestTempDirsAfter"] != 0:
        raise RuntimeError("application over-limit left an upload temp directory")
    return {
        "requestedBytes": APP_FILE_MIB * MiB + 1,
        "singleFileLimitBytes": APP_FILE_MIB * MiB,
        "response": asdict(observed),
        "elapsedMs": elapsed,
        "submissionCountBefore": before_submissions,
        "submissionCountAfter": after["submissionsAfter"],
        "storageFilesBefore": before_storage,
        "storageFilesAfter": after["storageFilesAfter"],
        "requestTempDirsAfter": after["requestTempDirsAfter"],
        "nginxClientAndProxyTempFilesAfter": after[
            "nginxClientAndProxyTempFilesAfter"
        ],
    }


def _run_nginx_boundary(
    base_url: str,
    ca_path: str,
    factory: Any,
    fixture: SyntheticFixture,
    token: str,
    work_dir: Path,
    nginx_container: str,
) -> dict[str, Any]:
    assignment_id = fixture.boundary_assignment_id
    valid_block = os.urandom(MiB)
    valid_sha = _synthetic_sha256(NGINX_VALID_FILE_BYTES, valid_block)
    valid, valid_payload = _upload_once(
        base_url,
        ca_path,
        token,
        assignment_id,
        filename="nginx-600m-valid-side.pdf",
        size=NGINX_VALID_FILE_BYTES,
        block=valid_block,
        timeout_seconds=900,
    )
    if valid.status != 200:
        raise RuntimeError("valid request below the Nginx 600 MiB boundary was not accepted")
    if valid.requestContentLength is None or valid.requestContentLength >= NGINX_LIMIT_BYTES:
        raise RuntimeError("valid upload did not record a multipart body below 600 MiB")
    if valid_payload.get("totalSize") != NGINX_VALID_FILE_BYTES:
        raise RuntimeError("valid below-boundary upload receipt has an unexpected size")
    metadata = (valid_payload.get("files") or [{}])[0]
    if metadata.get("sha256") != valid_sha:
        raise RuntimeError("valid below-boundary upload receipt SHA-256 differs from sent bytes")
    submission_id = str(valid_payload["id"])
    storage_id = str(metadata["storageId"])
    valid_download = _download_submission(
        base_url,
        ca_path,
        token,
        submission_id,
        storage_id,
        expected_size=NGINX_VALID_FILE_BYTES,
        expected_sha256=valid_sha,
        timeout_seconds=900,
    )

    before_submissions = len(_db_submission_ids(factory, assignment_id))
    before_storage = _storage_regular_file_count(work_dir / "storage")
    started = time.perf_counter()
    rejected, _rejected_payload = _upload_once(
        base_url,
        ca_path,
        token,
        assignment_id,
        filename="nginx-600m-reject-side.pdf",
        size=NGINX_LIMIT_BYTES,
        block=os.urandom(MiB),
        timeout_seconds=300,
    )
    reject_elapsed = round((time.perf_counter() - started) * 1000, 3)
    after = _failure_no_side_effects(
        factory,
        assignment_id,
        work_dir / "storage",
        work_dir / "upload-tmp",
        nginx_container,
    )
    if rejected.status != 413:
        raise RuntimeError("request above the Nginx 600 MiB boundary did not return 413")
    if rejected.requestContentLength is None or rejected.requestContentLength <= NGINX_LIMIT_BYTES:
        raise RuntimeError("rejected upload did not record a multipart body above 600 MiB")
    if rejected.appJson or rejected.errorCode is not None:
        raise RuntimeError("Nginx boundary rejection unexpectedly looks like an application JSON error")
    if after["submissionsAfter"] != before_submissions:
        raise RuntimeError("Nginx boundary rejection changed the submission count")
    if after["storageFilesAfter"] != before_storage:
        raise RuntimeError("Nginx boundary rejection added a storage object")
    if after["requestTempDirsAfter"] != 0:
        raise RuntimeError("Nginx boundary rejection left an upload temp directory")
    return {
        "validSide": {
            "fileBytes": NGINX_VALID_FILE_BYTES,
            "nginxRequestLimitBytes": NGINX_LIMIT_BYTES,
            "multipartContentLengthBytes": valid.requestContentLength,
            "response": asdict(valid),
            "receiptSha256": valid_sha,
            "download": valid_download,
        },
        "rejectSide": {
            "fileBytes": NGINX_LIMIT_BYTES,
            "nginxRequestLimitBytes": NGINX_LIMIT_BYTES,
            "multipartContentLengthBytes": rejected.requestContentLength,
            "response": asdict(rejected),
            "elapsedMs": reject_elapsed,
            "submissionCountBefore": before_submissions,
            "submissionCountAfter": after["submissionsAfter"],
            "storageFilesBefore": before_storage,
            "storageFilesAfter": after["storageFilesAfter"],
            "requestTempDirsAfter": after["requestTempDirsAfter"],
            "nginxClientAndProxyTempFilesAfter": after[
                "nginxClientAndProxyTempFilesAfter"
            ],
        },
    }


# --------------------------------------------------------------------------- #
# One-gigabyte asynchronous export through the proxy                           #
# --------------------------------------------------------------------------- #


def _write_storage_source(
    storage: Any,
    storage_id: str,
    *,
    size: int,
    block: bytes,
) -> str:
    destination = Path(storage.path_for(storage_id))
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_path = destination.with_name(destination.name + ".part")
    digest = hashlib.sha256()
    remaining = size
    try:
        with open(temp_path, "wb") as output:
            while remaining:
                take = min(remaining, len(block))
                chunk = block[:take]
                output.write(chunk)
                digest.update(chunk)
                remaining -= take
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp_path, destination)
    finally:
        temp_path.unlink(missing_ok=True)
    return digest.hexdigest()


def _prepare_package_submission(
    factory: Any,
    fixture: SyntheticFixture,
    work_dir: Path,
) -> dict[str, Any]:
    from app.adapters.storage_service import LocalDiskStorageService
    from app.repository import Repository

    student = fixture.students[-1]
    storage_id = f"proxy-package/{uuid.uuid4().hex}.pdf"
    source_block = os.urandom(MiB)
    size = PACKAGE_MIB * MiB
    started = time.perf_counter()
    storage = LocalDiskStorageService(str(work_dir / "storage"))
    source_sha = _write_storage_source(
        storage, storage_id, size=size, block=source_block
    )
    with factory() as session:
        with Repository(session).transaction():
            Repository(session).upsert_submission(
                student_id=student["id"],
                assignment_id=fixture.package_assignment_id,
                files=[
                    {
                        "name": "one-gib-synthetic.pdf",
                        "size": size,
                        "type": ".pdf",
                        "storageId": storage_id,
                        "sha256": source_sha,
                    }
                ],
                comment="合成 1 GiB 导出演练",
                submitted_at=datetime.now(timezone.utc).replace(tzinfo=None),
            )
    return {
        "sourceBytes": size,
        "sourceSha256": source_sha,
        "storageId": storage_id,
        "sourceWriteSeconds": round(time.perf_counter() - started, 3),
    }


def _wait_for_export(
    base_url: str,
    ca_path: str,
    token: str,
    job_id: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    started = time.perf_counter()
    polls = 0
    with httpx.Client(verify=ca_path, timeout=60, trust_env=False) as client:
        while True:
            response = client.get(
                f"{base_url}/api/export-jobs/{job_id}",
                headers={"Authorization": f"Bearer {token}"},
            )
            polls += 1
            if response.status_code != 200:
                raise RuntimeError("export job polling through Nginx failed")
            body = response.json()
            if body.get("status") in {
                "succeeded",
                "partial",
                "failed",
                "cancelled",
                "expired",
            }:
                return body, {
                    "polls": polls,
                    "seconds": round(time.perf_counter() - started, 3),
                    "response": asdict(_observe(response, 0.0, response.content)),
                }
            if time.perf_counter() - started > EXPORT_SETTLE_SECONDS:
                raise RuntimeError("asynchronous export did not settle before timeout")
            time.sleep(0.25)


def _download_export(
    base_url: str,
    ca_path: str,
    token: str,
    job_id: str,
    destination: Path,
) -> dict[str, Any]:
    started = time.perf_counter()
    digest = hashlib.sha256()
    downloaded = 0
    with httpx.Client(
        verify=ca_path,
        timeout=1800,
        trust_env=False,
        limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
    ) as client:
        token_response = client.post(
            f"{base_url}/api/export-jobs/{job_id}/download-token",
            headers={"Authorization": f"Bearer {token}"},
        )
        if token_response.status_code != 200:
            raise RuntimeError("export one-time download token request failed")
        download_url = str(token_response.json().get("url", ""))
        if not download_url.startswith("/api/"):
            raise RuntimeError("export download URL is not on the /api proxy route")
        full_url = f"{base_url}{download_url}"
        with client.stream("GET", full_url) as response:
            if response.status_code != 200:
                raise RuntimeError("export download through Nginx failed")
            headers = dict(response.headers)
            with open(destination, "wb") as output:
                for chunk in response.iter_bytes(MiB):
                    output.write(chunk)
                    downloaded += len(chunk)
                    digest.update(chunk)
            if not destination.exists() or destination.stat().st_size != downloaded:
                raise RuntimeError("export download length differs from written bytes")
        second = client.get(full_url)
    elapsed = time.perf_counter() - started
    content_length = headers.get("content-length")
    work_started = time.perf_counter()
    verification = _verify_export_zip(
        destination,
        source_sha256=None,
        expected_package_bytes=PACKAGE_MIB * MiB,
    )
    verify_seconds = round(time.perf_counter() - work_started, 3)
    downloaded_sha = digest.hexdigest()
    if content_length is not None and int(content_length) != downloaded:
        raise RuntimeError("export Content-Length differs from streamed bytes")
    if second.status_code != 410:
        raise RuntimeError("one-time export download token was not invalidated after use")
    return {
        "status": 200,
        "bytes": downloaded,
        "sha256": downloaded_sha,
        "contentLength": int(content_length) if content_length is not None else None,
        "mediaType": headers.get("content-type", ""),
        "server": headers.get("server", ""),
        "requestIdPresent": bool(headers.get("x-request-id")),
        "elapsedSeconds": round(elapsed, 3),
        "throughputMiBPerSecond": round(downloaded / MiB / max(elapsed, 0.001), 3),
        "verificationSeconds": verify_seconds,
        "oneTimeTokenSecondUseStatus": second.status_code,
        **verification,
    }


def _sha256_zip_member(archive: zipfile.ZipFile, name: str) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with archive.open(name, "r") as source:
        while True:
            chunk = source.read(MiB)
            if not chunk:
                break
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def _verify_export_zip(
    path: Path,
    *,
    source_sha256: Optional[str],
    expected_package_bytes: int,
) -> dict[str, Any]:
    with zipfile.ZipFile(path) as archive:
        crc_ok = archive.testzip() is None
        if not crc_ok:
            raise RuntimeError("export ZIP CRC verification failed")
        names = archive.namelist()
        manifests = [name for name in names if name.rsplit("/", 1)[-1] == "manifest.json"]
        missing_documents = [
            name for name in names if name.rsplit("/", 1)[-1] == "缺失清单.json"
        ]
        if len(manifests) != 1 or len(missing_documents) != 1:
            raise RuntimeError("export ZIP control files are missing or duplicated")
        manifest_name = manifests[0]
        missing_name = missing_documents[0]
        manifest = json.loads(archive.read(manifest_name))
        missing = json.loads(archive.read(missing_name))
        entries = manifest.get("files")
        missing_items = missing.get("items")
        if not isinstance(entries, list) or not isinstance(missing_items, list):
            raise RuntimeError("export ZIP manifest structure is invalid")
        if int(missing.get("count", -1)) != len(missing_items):
            raise RuntimeError("export missing-file manifest count is inconsistent")
        if len(missing_items) != 0:
            raise RuntimeError("1 GiB complete export unexpectedly contains missing files")

        seen: set[str] = set()
        attachment_bytes = 0
        attachment_entries = 0
        for entry in entries:
            if not isinstance(entry, dict):
                raise RuntimeError("export manifest entry is not an object")
            member = entry.get("path")
            expected_bytes = entry.get("bytes")
            expected_sha = entry.get("sha256")
            if not isinstance(member, str) or member not in names or member in seen:
                raise RuntimeError("export manifest path is absent or duplicated in the ZIP")
            if not isinstance(expected_bytes, int) or not isinstance(expected_sha, str):
                raise RuntimeError("export manifest contains invalid byte/hash fields")
            actual_bytes, actual_sha = _sha256_zip_member(archive, member)
            if actual_bytes != expected_bytes or actual_sha != expected_sha:
                raise RuntimeError("export ZIP member differs from its manifest entry")
            seen.add(member)
            if "studentId" in entry and "assignmentId" in entry:
                attachment_entries += 1
                attachment_bytes += actual_bytes
                if source_sha256 is not None and actual_sha != source_sha256:
                    raise RuntimeError("export attachment SHA-256 differs from source object")
        if seen != set(names) - {manifest_name}:
            raise RuntimeError("export manifest does not cover every non-manifest ZIP member")
        if attachment_entries != 1 or attachment_bytes != expected_package_bytes:
            raise RuntimeError("export attachment count or bytes are inconsistent")
        return {
            "zipCrcVerified": crc_ok,
            "archiveMembers": len(names),
            "manifestEntryCount": len(entries),
            "manifestCoversEveryMember": True,
            "missingCount": 0,
            "attachmentEntries": attachment_entries,
            "attachmentBytes": attachment_bytes,
        }


def _run_package_export(
    base_url: str,
    ca_path: str,
    factory: Any,
    fixture: SyntheticFixture,
    teacher_token: str,
    work_dir: Path,
) -> dict[str, Any]:
    prepared = _prepare_package_submission(factory, fixture, work_dir)
    package_started = time.perf_counter()
    create_started = time.perf_counter()
    with httpx.Client(verify=ca_path, timeout=60, trust_env=False) as client:
        created = client.post(
            f"{base_url}/api/export-jobs",
            headers={"Authorization": f"Bearer {teacher_token}"},
            json={
                "scopeType": "assignment",
                "scopeId": fixture.package_assignment_id,
                "exportType": "archive",
            },
        )
    if created.status_code != 200:
        raise RuntimeError("asynchronous export creation through Nginx failed")
    create_elapsed = round(time.perf_counter() - create_started, 3)
    created_body = created.json()
    job_id = str(created_body.get("id", ""))
    if not job_id:
        raise RuntimeError("asynchronous export creation returned no job id")
    settled, polling = _wait_for_export(base_url, ca_path, teacher_token, job_id)
    if settled.get("status") != "succeeded":
        raise RuntimeError("1 GiB asynchronous export did not succeed")
    if settled.get("missingCount") != 0:
        raise RuntimeError("1 GiB asynchronous export reports missing files")
    destination = work_dir / "tmp" / "proxy-drill-export-download.zip"
    download = _download_export(
        base_url, ca_path, teacher_token, job_id, destination
    )
    # Re-run manifest verification with the known source hash and delete the large
    # download immediately after evidence values are captured.
    with zipfile.ZipFile(destination) as archive:
        manifest_name = next(
            name for name in archive.namelist() if name.endswith("/manifest.json")
        )
        manifest = json.loads(archive.read(manifest_name))
        attachment = next(
            entry
            for entry in manifest["files"]
            if isinstance(entry, dict)
            and "studentId" in entry
            and "assignmentId" in entry
        )
    if attachment.get("sha256") != prepared["sourceSha256"]:
        raise RuntimeError("export attachment manifest SHA-256 differs from source object")
    if attachment.get("bytes") != prepared["sourceBytes"]:
        raise RuntimeError("export attachment manifest size differs from source object")
    download["sourceSha256Matched"] = True
    download["sourceBytesMatched"] = True
    destination.unlink(missing_ok=True)
    return {
        "inputBytes": prepared["sourceBytes"],
        "sourceSha256": prepared["sourceSha256"],
        "sourceWriteSeconds": prepared["sourceWriteSeconds"],
        "createElapsedSeconds": create_elapsed,
        "packageStageSeconds": round(time.perf_counter() - package_started, 3),
        "createResponse": asdict(_observe(created, 0.0, created.content)),
        "polling": polling,
        "status": settled.get("status"),
        "progress": settled.get("progress"),
        "missingCount": settled.get("missingCount"),
        "filesTotal": settled.get("filesTotal"),
        "filesDone": settled.get("filesDone"),
        "download": download,
        "exportLimit": {
            "environmentExportMaxMb": PACKAGE_EXPORT_MAX_MIB,
            "defaultExportMaxMb": DEFAULT_EXPORT_MAX_MIB,
            "differenceMb": PACKAGE_EXPORT_MAX_MIB - DEFAULT_EXPORT_MAX_MIB,
            "effectiveBytes": PACKAGE_EXPORT_MAX_MIB * MiB,
            "note": "isolated fixture adds 100 MiB for ZIP64/control-file overhead; not a production default",
        },
    }


# --------------------------------------------------------------------------- #
# Nginx log and resource evidence                                             #
# --------------------------------------------------------------------------- #


def _proxy_log_summary(container_name: str) -> dict[str, Any]:
    result = _run_command(["docker", "logs", container_name], check=False, timeout=60)
    entries: list[dict[str, Any]] = []
    for line in (result.stdout + "\n" + result.stderr).splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("event") in {
            "nginx_tls_request",
            "nginx_api_request",
        }:
            entries.append(item)
    summary: dict[str, Any] = {}
    for event in ("nginx_tls_request", "nginx_api_request"):
        selected = [item for item in entries if item.get("event") == event]
        statuses: dict[str, int] = {}
        upstream_statuses: dict[str, int] = {}
        for item in selected:
            status = str(item.get("status"))
            statuses[status] = statuses.get(status, 0) + 1
            upstream = str(item.get("upstreamStatus", ""))
            if upstream:
                upstream_statuses[upstream] = upstream_statuses.get(upstream, 0) + 1
        durations = []
        for item in selected:
            try:
                durations.append(float(item.get("durationSeconds", 0)) * 1000.0)
            except (TypeError, ValueError):
                pass
        summary[event] = {
            "requests": len(selected),
            "statuses": dict(sorted(statuses.items())),
            "upstreamStatuses": dict(sorted(upstream_statuses.items())),
            "latencyMs": _latency_summary(durations),
            "responseBytes": sum(
                int(item.get("responseBytes", 0) or 0) for item in selected
            ),
        }
    return summary


def _docker_stats(container_name: str) -> Optional[dict[str, Any]]:
    result = _run_command(
        [
            "docker",
            "stats",
            "--no-stream",
            "--format",
            "{{.MemUsage}}|{{.CPUPerc}}|{{.NetIO}}|{{.BlockIO}}",
            container_name,
        ],
        check=False,
        timeout=30,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    parts = result.stdout.strip().split("|")
    if len(parts) != 4:
        return None
    return {
        "memoryUsageAtEnd": parts[0],
        "cpuPercentAtEnd": parts[1],
        "networkIoAtEnd": parts[2],
        "blockIoAtEnd": parts[3],
    }


def _write_evidence(evidence_dir: Path, report: dict[str, Any]) -> Path:
    evidence_dir.mkdir(parents=True, exist_ok=False)
    report_path = evidence_dir / "proxy-drill-report.json"
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    summary = {
        "status": report.get("status"),
        "measuredAt": report.get("measuredAt"),
        "nginx": report.get("nginx", {}),
        "results": {
            key: report.get(key)
            for key in (
                "concurrentUploads",
                "applicationOverLimit",
                "nginxBoundary",
                "packageExport",
                "proxyLog",
                "resources",
            )
        },
        "limitations": report.get("limitations", []),
    }
    (evidence_dir / "proxy-drill-summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return report_path


# --------------------------------------------------------------------------- #
# CLI                                                                          #
# --------------------------------------------------------------------------- #


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-1gib", action="store_true")
    parser.add_argument("--work-root", default="/var/tmp")
    parser.add_argument("--evidence-root", default="/var/tmp")
    parser.add_argument("--nginx-image", default=EXPECTED_NGINX_IMAGE)
    parser.add_argument("--keep-work-dir", action="store_true")
    parser.add_argument("--debug", action="store_true", help=argparse.SUPPRESS)
    return parser


def _sanitize_exception_message(exc: BaseException) -> str:
    # Exception text can contain absolute paths or third-party response details.
    return f"{type(exc).__name__}: details suppressed"


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    sizes = DrillSizes()
    if not args.confirm_1gib:
        print(
            "refusing to run: pass --confirm-1gib after checking memory, disk and time budget",
            file=sys.stderr,
        )
        return 2
    work_root = Path(args.work_root).expanduser().resolve()
    evidence_root = Path(args.evidence_root).expanduser().resolve()
    if work_root == Path("/tmp") or str(work_root).startswith("/tmp/"):
        print("refusing /tmp because it may be tmpfs; use /var/tmp", file=sys.stderr)
        return 2
    if evidence_root == Path("/tmp") or str(evidence_root).startswith("/tmp/"):
        print("refusing /tmp for evidence; use /var/tmp", file=sys.stderr)
        return 2
    work_root.mkdir(parents=True, exist_ok=True)
    evidence_root.mkdir(parents=True, exist_ok=True)
    run_id = uuid.uuid4().hex
    work_dir = Path(
        tempfile.mkdtemp(prefix="file-upload-proxy-drill-work-", dir=work_root)
    )
    evidence_dir = evidence_root / f"file-upload-proxy-drill-evidence-{run_id[:12]}"
    started_at = datetime.now(timezone.utc)
    started = time.perf_counter()
    password = secrets.token_urlsafe(32)
    report: dict[str, Any] = {
        "schemaVersion": 1,
        "status": "running",
        "runId": run_id,
        "coordinatorTaskId": "task_4bf4b1db7924",
        "measuredAt": started_at.isoformat(),
        "platform": {
            "python": platform.python_version(),
            "system": platform.system(),
            "release": platform.release(),
        },
        "sizes": asdict(sizes),
        "isolation": {
            "temporaryWorkDirectory": True,
            "evidenceDirectoryRetained": True,
            "workRoot": "/var/tmp",
            "loopbackOnly": True,
            "dotenvRead": False,
            "realUserDataRead": False,
            "realStorageRead": False,
            "realMailUsed": False,
            "hostTrustStoreModified": False,
            "externalServices": False,
            "syntheticCredentialsOnly": True,
        },
        "limitations": [
            "synthetic SQLite and LocalDisk rather than production PostgreSQL/MinIO",
            "single-host loopback Uvicorn and local Nginx container rather than deployed replicas",
            "temporary local CA is trusted only by this drill process, not installed system-wide",
            "1 GiB export used EXPORT_MAX_MB=1124 in the isolated fixture to reserve ZIP64/control overhead",
            "results do not establish an SLA for the production host or network",
        ],
    }
    backend: Optional[subprocess.Popen[bytes]] = None
    engine = None
    container_name: Optional[str] = None
    nginx_info: Optional[dict[str, Any]] = None
    stage = "preflight"
    try:
        report["preflight"] = _preflight(sizes)
        stage = "source-copy"
        export_max_mib = PACKAGE_EXPORT_MAX_MIB
        backend_root, isolated_nginx_config = _copy_isolated_sources(work_dir)
        env = _activate_isolation(work_dir, backend_root, export_max_mib)
        report["sourceCopy"] = {
            "explicitBackendApp": True,
            "explicitBackendTools": True,
            "explicitPyproject": True,
            "explicitFrontendNginxConfig": True,
            "dotenvCopied": False,
            "databaseCopied": False,
            "storageCopied": False,
        }
        stage = "synthetic-seed"
        seeded = _seed_fixture(work_dir, password)
        fixture: SyntheticFixture = seeded["fixture"]
        engine = seeded["engine"]
        factory = seeded["factory"]
        report["syntheticFixture"] = {
            "classes": 1,
            "students": len(fixture.students),
            "assignments": 3,
            "appFileLimitMiB": APP_FILE_MIB,
            "nginxRequestLimitMiB": NGINX_LIMIT_MIB,
            "packageMiB": PACKAGE_MIB,
        }

        stage = "backend-start"
        image_id = _docker_image_id(args.nginx_image)
        backend, backend_socket = _start_backend(work_dir, backend_root, env)
        stage = "nginx-start"
        nginx_info = _start_nginx(
            work_dir,
            backend_socket,
            config_path=isolated_nginx_config,
            image=args.nginx_image,
            expected_image_id=image_id,
            run_id=run_id,
        )
        container_name = nginx_info["containerName"]
        base_url = nginx_info["baseUrl"]
        ca_path = nginx_info["caCertPath"]
        report["limitsAndTimeouts"] = {
            "applicationSingleFileMiB": APP_FILE_MIB,
            "applicationTotalMiB": 550,
            "applicationRequestBoundaryMiB": 600,
            "nginxClientMaxBodyMiB": 600,
            "nginxClientBodyTimeoutSeconds": 1800,
            "nginxClientHeaderTimeoutSeconds": 60,
            "nginxProxyConnectTimeoutSeconds": 10,
            "nginxProxySendTimeoutSeconds": 1800,
            "nginxProxyReadTimeoutSeconds": 1800,
            "nginxRequestBuffering": False,
            "nginxResponseBuffering": False,
            "applicationExportTimeoutSeconds": 1800,
            "packageDownloadClientTimeoutSeconds": 1800,
        }
        report["nginx"] = {
            "image": nginx_info["image"],
            "imageId": nginx_info["imageId"],
            "version": nginx_info["nginxVersion"],
            "sourceConfigSha256": nginx_info["sourceConfigSha256"],
            "renderedConfigSha256": nginx_info["renderedConfigSha256"],
            "upstreamReplacements": nginx_info["upstreamReplacements"],
            "tlsEnabled": True,
            "tlsVerifiedAgainstTemporaryCA": True,
            "temporaryCaFingerprintSha256": nginx_info["caFingerprintSha256"],
            "publishedBinding": nginx_info["publishedBinding"],
            "tlsWrapperRequestBuffering": False,
            "backendTransport": "unix-domain-socket",
            "backendTcpPortOpened": False,
            "realProxyRequestBodyLimitMiB": NGINX_LIMIT_MIB,
            "realProxyRequestBuffering": False,
            "realProxyResponseBuffering": False,
            "realProxyReadTimeoutSeconds": 1800,
        }

        stage = "synthetic-login"
        admin_token = _login_staff(factory, "proxy-admin-synthetic", password)
        teacher_token = _login_staff(factory, "proxy-teacher-synthetic", password)
        student_tokens = [
            _login_student(
                factory,
                fixture.school,
                student["student_id"],
                password,
            )
            for student in fixture.students
        ]
        if len(student_tokens) != len(fixture.students):
            raise RuntimeError("synthetic student token construction failed")

        with ResourceMonitor(work_dir, backend_pid=backend.pid) as monitor:
            stage = "tls-health"
            health_started = time.perf_counter()
            health_response = httpx.get(
                f"{base_url}/api/health",
                verify=ca_path,
                timeout=30,
                trust_env=False,
            )
            report["tlsHealth"] = asdict(
                _observe(
                    health_response,
                    (time.perf_counter() - health_started) * 1000,
                    health_response.content,
                )
            )
            stage = "concurrent-uploads"
            report["concurrentUploads"] = _run_concurrent_uploads(
                base_url,
                ca_path,
                factory,
                fixture,
                student_tokens[:APP_CONCURRENCY],
            )
            stage = "application-over-limit"
            report["applicationOverLimit"] = _run_application_overlimit(
                base_url,
                ca_path,
                factory,
                fixture,
                student_tokens[APP_CONCURRENCY - 1],
                work_dir,
                container_name,
            )
            stage = "nginx-boundary"
            report["nginxBoundary"] = _run_nginx_boundary(
                base_url,
                ca_path,
                factory,
                fixture,
                student_tokens[APP_CONCURRENCY],
                work_dir,
                container_name,
            )
            stage = "package-export"
            report["packageExport"] = _run_package_export(
                base_url,
                ca_path,
                factory,
                fixture,
                teacher_token,
                work_dir,
            )
            # The teacher token variable is also reused by the one-time download
            # inside _run_package_export.  Admin token is exercised only for login
            # and is intentionally not included in evidence.
            del admin_token
            report["proxyLog"] = _proxy_log_summary(container_name)
            report["nginxStatsAtEnd"] = _docker_stats(container_name)
            report["resources"] = {
                "peakToolRssMiB": round(monitor.peak_tool_rss / MiB, 1),
                "peakBackendRssMiB": round(monitor.peak_backend_rss / MiB, 1),
                "peakIsolatedWorkDirMiB": round(monitor.peak_work_dir / MiB, 1),
                "minimumSystemAvailableMemoryMiB": round(
                    monitor.min_available_memory / MiB, 1
                ),
                "minimumFreeDiskMiB": round(monitor.min_free_disk / MiB, 1),
                "finalIsolatedWorkDirMiB": round(_directory_bytes(work_dir) / MiB, 1),
            }
        report["status"] = "succeeded"
    except BaseException as exc:
        report["status"] = "failed"
        report["failure"] = {
            "type": type(exc).__name__,
            "message": _sanitize_exception_message(exc),
            "stage": stage,
        }
        print(f"proxy drill failed: {type(exc).__name__} at {stage}", file=sys.stderr)
        if args.debug:
            traceback.print_exc()
    finally:
        _stop_nginx(container_name)
        _stop_process(backend)
        if engine is not None:
            try:
                engine.dispose()
            except Exception:
                pass
        report["elapsedSeconds"] = round(time.perf_counter() - started, 3)
        if args.keep_work_dir:
            report["workDirectoryRetained"] = str(work_dir)
        else:
            shutil.rmtree(work_dir, ignore_errors=True)
        report["evidenceDirectory"] = str(evidence_dir)
        try:
            report_path = _write_evidence(evidence_dir, report)
            print(str(report_path))
        except Exception as exc:
            print(f"could not write sanitized evidence: {type(exc).__name__}", file=sys.stderr)
    return 0 if report.get("status") == "succeeded" else 1


if __name__ == "__main__":
    raise SystemExit(main())
