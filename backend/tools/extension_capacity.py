#!/usr/bin/env python3
"""Isolated synthetic capacity and fault exercise for the extended API.

The tool always creates a fresh temporary SQLite database, local storage directory,
upload/export temp directories, and a loopback-only uvicorn server.  It never reads
``.env*``, never connects to an existing service, and never sends mail.  Results omit
paths, accounts, request bodies, credentials, and other potentially personal values.

Examples (run from a temporary copy of backend/):

  python tools/extension_capacity.py --profile small
  python tools/extension_capacity.py \\
      --profile full --confirm-full --report /tmp/extension-capacity.json

The ``full`` profile is the review target: 30 classes, 50 students per class, 10
assignments per class (15,000 submissions), 20 concurrent readers, 10 x 20 MiB
uploads, 20 storage-fault requests, and a 1,024 MiB export package.  It can require
multiple GiB of free temporary disk and several minutes.  It is never run implicitly.

The package fixture defaults to ``complete``: every student in the target assignment
gets a real isolated storage object, the export must be ``succeeded`` with zero missing
files, and every archived attachment is compared chunk-by-chunk with its source object.
Use ``--package-mode partial`` only to reproduce the historical 49-missing-file case.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import hashlib
import io
import json
import math
import os
import platform
import socket
import statistics
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import httpx

_BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(_BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(_BACKEND_ROOT))

MiB = 1024 * 1024
PROFILE_SMALL = "small"
PROFILE_FULL = "full"
PASSWORD = "Capacity#2026"
DEFAULT_EXPORT_MAX_MIB = 1024


@dataclass(frozen=True)
class Scenario:
    classes: int
    students_per_class: int
    assignments_per_class: int
    read_concurrency: int
    read_requests: int
    read_duration_seconds: float
    uploads: int
    upload_mib: int
    fault_requests: int
    fault_block_seconds: float
    fault_timeout_seconds: float
    package_mib: int
    package_mode: str


SCENARIOS: dict[str, Scenario] = {
    PROFILE_SMALL: Scenario(
        classes=2,
        students_per_class=8,
        assignments_per_class=2,
        read_concurrency=4,
        read_requests=24,
        read_duration_seconds=0.0,
        uploads=2,
        upload_mib=1,
        fault_requests=6,
        fault_block_seconds=1.0,
        fault_timeout_seconds=0.1,
        package_mib=0,
        package_mode="complete",
    ),
    PROFILE_FULL: Scenario(
        classes=30,
        students_per_class=50,
        assignments_per_class=10,
        read_concurrency=20,
        read_requests=50000,
        read_duration_seconds=300.0,
        uploads=10,
        upload_mib=20,
        fault_requests=20,
        fault_block_seconds=5.0,
        fault_timeout_seconds=0.1,
        package_mib=1024,
        package_mode="complete",
    ),
}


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
    value = ordered[lower] + (ordered[upper] - ordered[lower]) * (index - lower)
    return round(value, 3)


def _latency_summary(values: list[float]) -> dict[str, Any]:
    return {
        "count": len(values),
        "p50Ms": _percentile(values, 0.50),
        "p95Ms": _percentile(values, 0.95),
        "p99Ms": _percentile(values, 0.99),
        "maxMs": round(max(values), 3) if values else None,
        "meanMs": round(statistics.fmean(values), 3) if values else None,
    }


def _read_meminfo() -> dict[str, int]:
    values: dict[str, int] = {}
    try:
        with open("/proc/meminfo", "r", encoding="ascii") as source:
            for line in source:
                key, _, rest = line.partition(":")
                if key in {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}:
                    values[key] = int(rest.strip().split()[0]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return values


def _rss_bytes() -> Optional[int]:
    try:
        page_size = int(os.sysconf("SC_PAGE_SIZE"))
        with open("/proc/self/statm", "r", encoding="ascii") as statm:
            fields = statm.read().split()
        return int(fields[1]) * page_size
    except (OSError, ValueError, IndexError):
        return None


def _directory_bytes(path: Path) -> int:
    total = 0
    try:
        for root, _directories, files in os.walk(path):
            for filename in files:
                try:
                    total += os.path.getsize(os.path.join(root, filename))
                except OSError:
                    pass
    except OSError:
        pass
    return total


class ResourceMonitor:
    def __init__(self, work_dir: Path, interval_seconds: float = 0.1) -> None:
        self.work_dir = work_dir
        self.interval_seconds = interval_seconds
        self.peak_rss = _rss_bytes() or 0
        self.peak_work_dir = _directory_bytes(work_dir)
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="capacity-resource-monitor", daemon=True
        )

    def __enter__(self) -> "ResourceMonitor":
        self._thread.start()
        return self

    def __exit__(self, _exc_type, _exc, _traceback) -> None:
        self._stop.set()
        self._thread.join(timeout=2)
        self.peak_rss = max(self.peak_rss, _rss_bytes() or 0)
        self.peak_work_dir = max(self.peak_work_dir, _directory_bytes(self.work_dir))

    def _run(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            rss = _rss_bytes()
            if rss is not None:
                self.peak_rss = max(self.peak_rss, rss)
            self.peak_work_dir = max(self.peak_work_dir, _directory_bytes(self.work_dir))


def _preflight(scenario: Scenario) -> dict[str, Any]:
    memory = _read_meminfo()
    work_root = Path(tempfile.gettempdir())
    usage = os.statvfs(work_root)
    free_disk = int(usage.f_bavail) * int(usage.f_frsize)
    required_disk = (
        512 * MiB
        + scenario.uploads * scenario.upload_mib * MiB
        + scenario.package_mib * 3 * MiB
    )
    required_memory = (
        512 * MiB
        + scenario.read_concurrency * 8 * MiB
        + scenario.uploads * 3 * MiB
        + scenario.package_mib * MiB
    )
    available_memory = memory.get("MemAvailable", 0)
    cpu_count = os.cpu_count() or 1
    result = {
        "cpuCount": cpu_count,
        "availableMemoryMiB": round(available_memory / MiB, 1),
        "availableTempDiskMiB": round(free_disk / MiB, 1),
        "requiredMemoryMiB": round(required_memory / MiB, 1),
        "requiredTempDiskMiB": round(required_disk / MiB, 1),
    }
    if available_memory and available_memory < required_memory:
        raise RuntimeError(
            "insufficient available memory for the selected scenario: "
            f"need {result['requiredMemoryMiB']} MiB, have {result['availableMemoryMiB']} MiB"
        )
    if free_disk < required_disk:
        raise RuntimeError(
            "insufficient temporary disk for the selected scenario: "
            f"need {result['requiredTempDiskMiB']} MiB, have {result['availableTempDiskMiB']} MiB"
        )
    return result


def _configure_isolation(work_dir: Path) -> None:
    for directory in ("tmp", "storage", "upload-tmp", "export-tmp", "export-jobs"):
        (work_dir / directory).mkdir(parents=True, exist_ok=True)
    database_url = f"sqlite+pysqlite:///{work_dir / 'capacity.db'}"
    os.environ.update(
        {
            "DATABASE_URL": database_url,
            "STORAGE_BACKEND": "local",
            "STORAGE_DIR": str(work_dir / "storage"),
            "UPLOAD_TEMP_DIR": str(work_dir / "upload-tmp"),
            "EXPORT_TEMP_DIR": str(work_dir / "export-tmp"),
            "EXPORT_JOB_DIR": str(work_dir / "export-jobs"),
            "TMPDIR": str(work_dir / "tmp"),
            "AUTH_SECRET_KEY": "capacity-only-secret-key-0123456789abcdef",
            "APP_ENV": "test",
            "ENVIRONMENT": "test",
            "SMTP_HOST": "127.0.0.1",
            "SMTP_PORT": "1",
            "SMTP_TLS": "none",
            "SMTP_USE_TLS": "false",
            "MINIO_ENDPOINT": "127.0.0.1:1",
            "MINIO_ACCESS_KEY": "capacity-only",
            "MINIO_SECRET_KEY": "capacity-only",
            "MINIO_BUCKET": "capacity-only",
            "EXPORT_JOB_INLINE_WORKER": "true",
            "TELEMETRY_LOG_REQUESTS": "false",
            "TELEMETRY_LOOP_INTERVAL_SECONDS": "0.1",
        }
    )
    tempfile.tempdir = str(work_dir / "tmp")

    # app.config.load_app_env is called by app.main.  Point it at a path that does
    # not exist before importing the app so a developer checkout's .env is never read.
    import app.config as app_config

    app_config.ENV_PATH = str(work_dir / "__disabled.env")


def _seed_synthetic_data(work_dir: Path, scenario: Scenario) -> dict[str, Any]:
    from app.db import create_all, create_db_engine, create_session_factory
    from app.models import Assignment, Class, Course, Submission, User
    from app.repository import Repository
    from app.services.password_service import hash_password

    engine = create_db_engine(f"sqlite+pysqlite:///{work_dir / 'capacity.db'}")
    create_all(engine)
    factory = create_session_factory(engine)
    session = factory()
    repo = Repository(session)
    password_hash = hash_password(PASSWORD)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    deadline = now + timedelta(days=30)
    class_records: list[dict[str, str]] = []
    student_records: list[dict[str, str]] = []
    assignment_by_class: dict[str, str] = {}

    with repo.transaction():
        admin = User(
            id=uuid.uuid4().hex,
            role="admin",
            account="capacity-admin",
            name="合成管理员",
            email="capacity-admin@example.invalid",
            password=password_hash,
            email_verified=True,
            created_at=now,
        )
        teacher = User(
            id=uuid.uuid4().hex,
            role="teacher",
            account="capacity-teacher",
            name="合成教师",
            email="capacity-teacher@example.invalid",
            password=password_hash,
            email_verified=True,
            created_at=now,
        )
        session.add_all([admin, teacher])
        session.flush()

        classes: list[Class] = []
        for class_index in range(scenario.classes):
            clazz = Class(
                id=uuid.uuid4().hex,
                school="容量合成大学",
                grade="2026",
                major=f"合成专业{class_index:02d}",
                teacher_id=teacher.id,
                created_at=now,
            )
            classes.append(clazz)
        session.add_all(classes)
        session.flush()

        students: list[User] = []
        for class_index, clazz in enumerate(classes):
            for student_index in range(scenario.students_per_class):
                student_id = f"C{class_index:03d}S{student_index:03d}"
                student = User(
                    id=uuid.uuid4().hex,
                    role="student",
                    account=student_id,
                    name=f"合成学生{class_index:03d}-{student_index:03d}",
                    email=f"capacity-{class_index:03d}-{student_index:03d}@example.invalid",
                    password=password_hash,
                    email_verified=True,
                    student_id=student_id,
                    class_id=clazz.id,
                    created_at=now,
                )
                students.append(student)
                student_records.append(
                    {
                        "id": student.id,
                        "student_id": student_id,
                        "school": clazz.school,
                        "class_id": clazz.id,
                    }
                )
            class_records.append({"id": clazz.id, "school": clazz.school})
        session.add_all(students)
        session.flush()

        courses: list[Course] = []
        assignments: list[Assignment] = []
        assignments_by_class: dict[str, list[str]] = {clazz.id: [] for clazz in classes}
        for class_index, clazz in enumerate(classes):
            course = Course(
                id=uuid.uuid4().hex,
                semester="2026 秋",
                name=f"容量课程{class_index:02d}",
                class_id=clazz.id,
                teacher_id=teacher.id,
                created_at=now,
            )
            courses.append(course)
            session.add(course)
            session.flush()
            for assignment_index in range(scenario.assignments_per_class):
                assignment = Assignment(
                    id=uuid.uuid4().hex,
                    title=f"容量作业{class_index:02d}-{assignment_index:02d}",
                    content="合成容量测试，无真实作业内容",
                    course_id=course.id,
                    allowed_extensions=[".pdf"],
                    max_file_size_mb=20,
                    deadline=deadline,
                    created_at=now,
                )
                assignments.append(assignment)
                assignments_by_class[clazz.id].append(assignment.id)
            assignment_by_class[clazz.id] = assignments_by_class[clazz.id][0]
        session.add_all(assignments)
        session.flush()

        students_by_class: dict[str, list[User]] = {clazz.id: [] for clazz in classes}
        for student in students:
            if student.class_id is not None:
                students_by_class[student.class_id].append(student)

        submissions: list[Submission] = []
        total_pairs = len(classes) * scenario.students_per_class * scenario.assignments_per_class
        for class_index, clazz in enumerate(classes):
            for student in students_by_class[clazz.id]:
                for assignment_id in assignments_by_class[clazz.id]:
                    if len(submissions) >= total_pairs:
                        break
                    submissions.append(
                        Submission(
                            id=uuid.uuid4().hex,
                            student_id=student.id,
                            assignment_id=assignment_id,
                            files=[
                                {
                                    "name": f"synthetic-{len(submissions):05d}.pdf",
                                    "size": 3,
                                    "type": ".pdf",
                                    "storageId": f"synthetic-{len(submissions):05d}",
                                }
                            ],
                            comment="合成容量数据",
                            submitted_at=now,
                        )
                    )
        session.add_all(submissions)
        session.flush()
        class_count = len(classes)
        student_count = len(students)
        assignment_count = len(assignments)
        submission_count = len(submissions)

    session.close()
    return {
        "engine": engine,
        "factory": factory,
        "teacher_id": teacher.id,
        "admin_id": admin.id,
        "students": student_records,
        "assignment_by_class": assignment_by_class,
        "counts": {
            "classes": class_count,
            "students": student_count,
            "assignments": assignment_count,
            "submissions": submission_count,
        },
    }


def _start_server(app: Any) -> tuple[Any, str, socket.socket, threading.Thread]:
    import uvicorn

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = int(sock.getsockname()[1])
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
        lifespan="on",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(
        target=server.run,
        kwargs={"sockets": [sock]},
        name="capacity-isolated-server",
        daemon=True,
    )
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 20
    last_error: Optional[Exception] = None
    while time.monotonic() < deadline:
        if not thread.is_alive() and not server.started:
            break
        try:
            response = httpx.get(f"{base_url}/health", timeout=1.0)
            if response.status_code == 200:
                return server, base_url, sock, thread
        except Exception as exc:  # loopback is still starting
            last_error = exc
        time.sleep(0.05)
    server.should_exit = True
    thread.join(timeout=5)
    sock.close()
    raise RuntimeError(f"isolated server did not become ready: {type(last_error).__name__}")


def _login_staff(
    factory: Any, account: str, password: str = PASSWORD
) -> str:
    from app.repository import Repository
    from app.services.auth_service import AuthService

    with factory() as session:
        result = AuthService(Repository(session)).login(
            account, password, datetime.now(timezone.utc)
        )
        assert result.ok and result.token is not None
        return result.token


def _login_student(
    factory: Any, school: str, student_id: str, password: str = PASSWORD
) -> str:
    from app.repository import Repository
    from app.services.auth_service import AuthService

    with factory() as session:
        result = AuthService(Repository(session)).login_student(
            school, student_id, password, datetime.now(timezone.utc)
        )
        assert result.ok and result.token is not None
        return result.token


def _run_read_load(
    base_url: str,
    token: str,
    scenario: Scenario,
) -> dict[str, Any]:
    paths = ("/classes/summary", "/assignments/summary", "/users", "/export-jobs")
    durations: list[float] = []
    statuses: list[int] = []
    response_bytes: list[int] = []
    gzip_bytes: list[int] = []
    per_path_durations: dict[str, list[float]] = {path: [] for path in paths}
    per_path_statuses: dict[str, list[int]] = {path: [] for path in paths}
    lock = threading.Lock()
    barrier = threading.Barrier(scenario.read_concurrency)
    deadline = (
        time.monotonic() + scenario.read_duration_seconds
        if scenario.read_duration_seconds > 0
        else None
    )

    def worker(worker_index: int) -> None:
        local_durations: list[float] = []
        local_statuses: list[int] = []
        local_sizes: list[int] = []
        local_gzip: list[int] = []
        local_by_path: dict[str, list[float]] = {path: [] for path in paths}
        local_status_by_path: dict[str, list[int]] = {path: [] for path in paths}
        remaining = math.ceil(scenario.read_requests / scenario.read_concurrency)
        with httpx.Client(timeout=30.0) as client:
            barrier.wait()
            for item_index in range(remaining):
                if deadline is not None and time.monotonic() >= deadline:
                    break
                index = worker_index + item_index * scenario.read_concurrency
                if index >= scenario.read_requests:
                    break
                path = paths[index % len(paths)]
                started = time.perf_counter()
                response = client.get(
                    f"{base_url}{path}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                elapsed = (time.perf_counter() - started) * 1000
                local_durations.append(elapsed)
                local_statuses.append(response.status_code)
                local_sizes.append(len(response.content))
                local_gzip.append(len(gzip.compress(response.content, compresslevel=1)))
                local_by_path[path].append(elapsed)
                local_status_by_path[path].append(response.status_code)
        with lock:
            durations.extend(local_durations)
            statuses.extend(local_statuses)
            response_bytes.extend(local_sizes)
            gzip_bytes.extend(local_gzip)
            for path in paths:
                per_path_durations[path].extend(local_by_path[path])
                per_path_statuses[path].extend(local_status_by_path[path])

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=scenario.read_concurrency,
        thread_name_prefix="capacity-read",
    ) as executor:
        futures = [executor.submit(worker, index) for index in range(scenario.read_concurrency)]
        for future in futures:
            future.result()

    failures = [status for status in statuses if status != 200]
    if failures:
        raise RuntimeError(f"read workload returned non-200 statuses: {sorted(set(failures))}")
    return {
        "concurrency": scenario.read_concurrency,
        "requests": len(statuses),
        "success": sum(status == 200 for status in statuses),
        "latency": _latency_summary(durations),
        "maxResponseBytes": max(response_bytes) if response_bytes else 0,
        "p95GzipResponseBytes": _percentile([float(value) for value in gzip_bytes], 0.95),
        "durationSeconds": scenario.read_duration_seconds,
        "perPath": {
            path: {
                "requests": len(per_path_durations[path]),
                "success": sum(status == 200 for status in per_path_statuses[path]),
                "latency": _latency_summary(per_path_durations[path]),
            }
            for path in paths
        },
    }


def _run_uploads(
    base_url: str,
    factory: Any,
    students: list[dict[str, str]],
    assignment_by_class: dict[str, str],
    scenario: Scenario,
) -> dict[str, Any]:
    selected = students[: min(scenario.uploads, len(students))]
    tokens: list[str] = []
    for item in selected:
        tokens.append(
            _login_student(factory, item["school"], item["student_id"])
        )
    payload_size = scenario.upload_mib * MiB
    payload = b"x" * payload_size
    barrier = threading.Barrier(len(selected)) if len(selected) > 1 else None
    durations: list[float] = []
    statuses: list[int] = []
    response_sizes: list[int] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        if barrier is not None:
            barrier.wait()
        assignment_id = assignment_by_class[selected[index]["class_id"]]
        started = time.perf_counter()
        with httpx.Client(timeout=max(120.0, scenario.upload_mib * 15.0)) as client:
            response = client.post(
                f"{base_url}/assignments/{assignment_id}/submissions",
                headers={"Authorization": f"Bearer {tokens[index]}"},
                files={
                    "files": (
                        f"capacity-{index:02d}.pdf",
                        io.BytesIO(payload),
                        "application/pdf",
                    )
                },
                data={
                    "comment": "合成容量上传",
                    "operationId": f"capacity-upload-{uuid.uuid4().hex}",
                },
            )
        elapsed = (time.perf_counter() - started) * 1000
        with lock:
            durations.append(elapsed)
            statuses.append(response.status_code)
            response_sizes.append(len(response.content))

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=len(selected), thread_name_prefix="capacity-upload"
    ) as executor:
        futures = [executor.submit(worker, index) for index in range(len(selected))]
        for future in futures:
            future.result()
    failures = [status for status in statuses if status != 200]
    if failures:
        raise RuntimeError(f"upload workload returned non-200 statuses: {sorted(set(failures))}")
    return {
        "concurrency": len(selected),
        "bytesPerFile": payload_size,
        "totalBytes": payload_size * len(selected),
        "success": sum(status == 200 for status in statuses),
        "latency": _latency_summary(durations),
        "maxResponseBytes": max(response_sizes) if response_sizes else 0,
    }


class _BlockingTimeoutStorage:
    def __init__(self, block_seconds: float, timeout_seconds: float) -> None:
        from app.adapters.storage_service import StorageResult, _run_with_timeout

        self.block_seconds = block_seconds
        self.timeout_seconds = timeout_seconds
        self._storage_result = StorageResult
        self._run_with_timeout = _run_with_timeout
        self.save_calls = 0
        self._lock = threading.Lock()

    def save_file(
        self,
        _object_name: str,
        _path: str,
        _size: int,
        timeout_seconds: float = 30.0,
        prefix: str | None = None,
    ) -> Any:
        del prefix
        with self._lock:
            self.save_calls += 1

        def block(cancel: threading.Event) -> None:
            del cancel
            time.sleep(self.block_seconds)

        _, error = self._run_with_timeout(block, timeout_seconds or self.timeout_seconds)
        assert error is not None
        return self._storage_result.timeout()

    def delete(self, _storage_id: str) -> bool:
        return True


def _worker_thread_count() -> int:
    return sum(
        1
        for thread in threading.enumerate()
        if thread.name.startswith("storage-io")
    )


def _run_faults(
    app: Any,
    base_url: str,
    factory: Any,
    students: list[dict[str, str]],
    assignment_by_class: dict[str, str],
    scenario: Scenario,
    upload_tmp: Path,
) -> dict[str, Any]:
    from app.api.deps import get_storage_service
    from app.repository import Repository

    selected = students[: min(scenario.fault_requests, len(students))]
    tokens = [_login_student(factory, item["school"], item["student_id"]) for item in selected]
    storage = _BlockingTimeoutStorage(
        scenario.fault_block_seconds, scenario.fault_timeout_seconds
    )
    app.dependency_overrides[get_storage_service] = lambda: storage
    durations: list[float] = []
    statuses: list[int] = []
    error_codes: list[str] = []
    max_worker_threads = 0
    lock = threading.Lock()
    stop_monitor = threading.Event()

    def monitor() -> None:
        nonlocal max_worker_threads
        while not stop_monitor.wait(0.01):
            max_worker_threads = max(max_worker_threads, _worker_thread_count())

    def worker(index: int) -> None:
        assignment_id = assignment_by_class[selected[index]["class_id"]]
        started = time.perf_counter()
        with httpx.Client(timeout=30.0) as client:
            response = client.post(
                f"{base_url}/assignments/{assignment_id}/submissions",
                headers={"Authorization": f"Bearer {tokens[index]}"},
                files={
                    "files": (
                        f"fault-{index:02d}.pdf",
                        b"x" * (128 * 1024),
                        "application/pdf",
                    )
                },
                data={
                    "comment": "合成故障",
                    "operationId": f"capacity-fault-{uuid.uuid4().hex}",
                },
            )
        elapsed = (time.perf_counter() - started) * 1000
        error_code = None
        try:
            error_code = response.json()["detail"]["error_code"]
        except Exception:
            error_code = "UNPARSEABLE"
        with lock:
            durations.append(elapsed)
            statuses.append(response.status_code)
            error_codes.append(str(error_code))

    with factory() as session:
        submissions_before = len(
            Repository(session).list_submissions(
                assignment_id=assignment_by_class[selected[0]["class_id"]]
            )
        )
    monitor_thread = threading.Thread(target=monitor, name="capacity-thread-monitor", daemon=True)
    monitor_thread.start()
    try:
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=len(selected), thread_name_prefix="capacity-fault"
        ) as executor:
            futures = [executor.submit(worker, index) for index in range(len(selected))]
            for future in futures:
                future.result()
    finally:
        stop_monitor.set()
        monitor_thread.join(timeout=2)
        app.dependency_overrides.pop(get_storage_service, None)

    with factory() as session:
        submissions_after = len(
            Repository(session).list_submissions(
                assignment_id=assignment_by_class[selected[0]["class_id"]]
            )
        )
    temp_dirs = list(upload_tmp.glob("submission-upload-*"))
    if any(status != 504 for status in statuses):
        raise RuntimeError(f"fault workload unexpected statuses: {sorted(set(statuses))}")
    if any(code != "STORAGE_TIMEOUT" for code in error_codes):
        raise RuntimeError(f"fault workload unexpected error codes: {sorted(set(error_codes))}")
    if temp_dirs:
        raise RuntimeError("fault workload left request temp directories behind")
    if submissions_after != submissions_before:
        raise RuntimeError("fault workload changed the submission count")

    # Wait for the deliberately blocked workers to exit.  The bounded executor can keep
    # up to four idle threads, but no more work or threads should accumulate.
    time.sleep(max(0.0, scenario.fault_block_seconds + 0.2))
    final_threads = _worker_thread_count()
    return {
        "concurrency": len(selected),
        "responses504": statuses.count(504),
        "timeoutErrorCodes": error_codes.count("STORAGE_TIMEOUT"),
        "latency": _latency_summary(durations),
        "maxStorageWorkerThreads": max_worker_threads,
        "storageWorkerThreadsAfterSettle": final_threads,
        "temporaryDirectoriesAfterFailure": len(temp_dirs),
        "submissionCountDelta": submissions_after - submissions_before,
        "saveCalls": storage.save_calls,
    }


def _sha256_zip_member(
    archive: zipfile.ZipFile, member: str, *, chunk_size: int = MiB
) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with archive.open(member, "r") as source:
        while True:
            chunk = source.read(chunk_size)
            if not chunk:
                break
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def _verify_zip_member_against_storage(
    archive: zipfile.ZipFile,
    member: str,
    storage: Any,
    storage_id: str,
    expected_size: int,
    expected_sha256: str,
    *,
    chunk_size: int = MiB,
) -> int:
    """Stream both ZIP bytes and the source object; require exact chunk equality."""

    source = storage.open_stream(storage_id)
    if source is None:
        raise RuntimeError("source storage object is missing during package verification")
    digest = hashlib.sha256()
    size = 0
    try:
        with archive.open(member, "r") as exported:
            while True:
                exported_chunk = exported.read(chunk_size)
                source_chunk = source.read(chunk_size)
                if exported_chunk != source_chunk:
                    raise RuntimeError("exported bytes differ from the source storage object")
                if not exported_chunk:
                    break
                size += len(exported_chunk)
                digest.update(exported_chunk)
    finally:
        try:
            source.close()
        except Exception:
            pass
    actual_sha256 = digest.hexdigest()
    if size != expected_size:
        raise RuntimeError("exported attachment byte count differs from metadata")
    if actual_sha256 != expected_sha256:
        raise RuntimeError("exported attachment SHA256 differs from metadata")
    return size


def _materialize_package_assignment(
    storage: Any,
    repo: Any,
    *,
    assignment_id: str,
    package_student_id: str,
    package_name: str,
    package_size: int,
    package_storage_id: str,
    package_sha256: str,
    package_mode: str,
) -> dict[str, Any]:
    """Materialize the package submission and, in complete mode, the whole roster."""

    assignment = repo.get_assignment(assignment_id)
    if assignment is None:
        raise RuntimeError("target assignment disappeared before package materialization")
    course = repo.get_course(assignment.course_id)
    if course is None:
        raise RuntimeError("target course disappeared before package materialization")
    students = sorted(
        repo.list_students(class_id=course.class_id),
        key=lambda student: (student.student_id or student.account, student.id),
    )
    if not students:
        raise RuntimeError("target assignment class has no students")

    materialized: list[dict[str, Any]] = []
    submitted_at = datetime.now(timezone.utc).replace(tzinfo=None)
    with repo.transaction():
        for index, student in enumerate(students):
            if student.id == package_student_id:
                name = package_name
                size = package_size
                storage_id = package_storage_id
                sha256 = package_sha256
            elif package_mode == "complete":
                name = f"{student.student_id or student.account}-complete.pdf"
                payload = (
                    f"complete-package|{student.student_id or student.account}|{index}\n"
                ).encode("utf-8") * 64
                size = len(payload)
                sha256 = hashlib.sha256(payload).hexdigest()
                result = storage.save(
                    name,
                    payload,
                    timeout_seconds=30.0,
                    prefix="capacity-complete",
                )
                if not result.ok or not result.storage_id:
                    raise RuntimeError("could not materialize a complete-mode attachment")
                storage_id = result.storage_id
            else:
                continue

            repo.upsert_submission(
                student_id=student.id,
                assignment_id=assignment_id,
                files=[
                    {
                        "name": name,
                        "size": size,
                        "type": ".pdf",
                        "storageId": storage_id,
                        "sha256": sha256,
                    }
                ],
                comment="合成完整大包导出",
                submitted_at=submitted_at,
            )
            materialized.append(
                {
                    "student_id": student.id,
                    "name": name,
                    "size": size,
                    "storage_id": storage_id,
                    "sha256": sha256,
                }
            )

    return {
        "expectedSubmissionCount": len(students),
        "materialized": materialized,
    }


def _verify_package_archive(
    downloaded_path: Path,
    storage: Any,
    materialized: list[dict[str, Any]],
    *,
    expected_submission_count: int,
    reported_missing_count: int,
) -> dict[str, Any]:
    """Validate ZIP CRC, manifest closure, exported hashes, and source byte equality."""

    with zipfile.ZipFile(downloaded_path) as archive:
        archive_integrity = archive.testzip() is None
        if not archive_integrity:
            raise RuntimeError("package export ZIP integrity check failed")
        names = archive.namelist()
        manifest_candidates = [
            name for name in names if name.rsplit("/", 1)[-1] == "manifest.json"
        ]
        missing_candidates = [
            name for name in names if name.rsplit("/", 1)[-1] == "缺失清单.json"
        ]
        if len(manifest_candidates) != 1 or len(missing_candidates) != 1:
            raise RuntimeError("package export control files are missing or duplicated")
        manifest_path = manifest_candidates[0]
        missing_path = missing_candidates[0]
        manifest = json.loads(archive.read(manifest_path))
        missing_document = json.loads(archive.read(missing_path))
        entries = manifest.get("files")
        if not isinstance(entries, list):
            raise RuntimeError("package export manifest has no files array")

        missing_items = missing_document.get("items")
        if not isinstance(missing_items, list):
            raise RuntimeError("package export missing manifest has no items array")
        missing_count = int(missing_document.get("count", -1))
        if missing_count != len(missing_items):
            raise RuntimeError("package export missing manifest count is inconsistent")
        if missing_count != reported_missing_count:
            raise RuntimeError("export job missingCount differs from the downloaded manifest")
        expected_missing = expected_submission_count - len(materialized)
        if missing_count != expected_missing:
            raise RuntimeError("export missing count differs from the prepared synthetic data")

        entry_paths: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise RuntimeError("package export manifest entry is not an object")
            path = entry.get("path")
            byte_count = entry.get("bytes")
            expected_sha256 = entry.get("sha256")
            if not isinstance(path, str) or path not in names:
                raise RuntimeError("package export manifest path is absent from the ZIP")
            if path in entry_paths:
                raise RuntimeError("package export manifest contains duplicate paths")
            if not isinstance(byte_count, int) or not isinstance(expected_sha256, str):
                raise RuntimeError("package export manifest entry has invalid size or SHA256")
            actual_size, actual_sha256 = _sha256_zip_member(archive, path)
            if actual_size != byte_count or actual_sha256 != expected_sha256:
                raise RuntimeError("package export member differs from its manifest entry")
            entry_paths.add(path)

        expected_manifested_paths = set(names) - {manifest_path}
        if entry_paths != expected_manifested_paths:
            raise RuntimeError("package export manifest does not cover every archived object")

        attachment_entries = [
            entry
            for entry in entries
            if isinstance(entry, dict)
            and "assignmentId" in entry
            and "studentId" in entry
        ]
        if len(attachment_entries) != len(materialized):
            raise RuntimeError("package export attachment count differs from prepared data")
        entries_by_student: dict[str, dict[str, Any]] = {}
        for entry in attachment_entries:
            student_id = str(entry["studentId"])
            if student_id in entries_by_student:
                raise RuntimeError("package export manifest duplicates a student attachment")
            entries_by_student[student_id] = entry

        verified_attachment_bytes = 0
        byte_compared_attachments = 0
        sha256_matched_attachments = 0
        for expected in materialized:
            entry = entries_by_student.get(expected["student_id"])
            if entry is None:
                raise RuntimeError("package export is missing an expected student attachment")
            if entry.get("originalName") != expected["name"]:
                raise RuntimeError("package export attachment name differs from metadata")
            if entry.get("bytes") != expected["size"]:
                raise RuntimeError("package export attachment size differs from metadata")
            if entry.get("sha256") != expected["sha256"]:
                raise RuntimeError("package export attachment SHA256 differs from metadata")
            if entry.get("expectedBytes") != expected["size"]:
                raise RuntimeError("package export expectedBytes differs from metadata")
            if entry.get("sizeMismatch") is True:
                raise RuntimeError("package export reports a size mismatch for a materialized file")
            member = str(entry["path"])
            verified_attachment_bytes += _verify_zip_member_against_storage(
                archive,
                member,
                storage,
                expected["storage_id"],
                expected["size"],
                expected["sha256"],
            )
            byte_compared_attachments += 1
            sha256_matched_attachments += 1

        return {
            "archiveIntegrity": archive_integrity,
            "archiveMembers": len(names),
            "manifestBytes": len(archive.read(manifest_path)),
            "missingManifestBytes": len(archive.read(missing_path)),
            "manifestEntryCount": len(entries),
            "verifiedManifestEntries": len(entry_paths),
            "expectedSubmissionCount": expected_submission_count,
            "materializedSubmissionCount": len(materialized),
            "missingCount": missing_count,
            "byteComparedAttachments": byte_compared_attachments,
            "sha256MatchedAttachments": sha256_matched_attachments,
            "verifiedAttachmentBytes": verified_attachment_bytes,
            "allExpectedAttachmentsPresent": len(materialized) == expected_submission_count,
        }


def _run_package_export(
    base_url: str,
    token: str,
    factory: Any,
    students: list[dict[str, str]],
    assignment_by_class: dict[str, str],
    scenario: Scenario,
    work_dir: Path,
) -> Optional[dict[str, Any]]:
    if scenario.package_mib <= 0:
        return None
    from app.adapters.storage_service import LocalDiskStorageService
    from app.repository import Repository

    target = students[0]
    assignment_id = assignment_by_class[target["class_id"]]
    source = work_dir / "tmp" / "capacity-package-source.pdf"
    block = os.urandom(MiB)
    digest = hashlib.sha256()
    with open(source, "wb") as target_file:
        for _ in range(scenario.package_mib):
            target_file.write(block)
            digest.update(block)
    size = scenario.package_mib * MiB
    storage = LocalDiskStorageService(os.environ["STORAGE_DIR"])
    result = storage.save_file(
        "capacity-package.pdf",
        str(source),
        size,
        timeout_seconds=max(120.0, scenario.package_mib * 2.0),
    )
    if not result.ok or not result.storage_id:
        raise RuntimeError("could not create synthetic package source object")
    package_storage_id = result.storage_id
    package_sha256 = digest.hexdigest()
    try:
        source.unlink()
    except OSError:
        pass
    with factory() as session:
        repo = Repository(session)
        prepared = _materialize_package_assignment(
            storage,
            repo,
            assignment_id=assignment_id,
            package_student_id=target["id"],
            package_name="capacity-package.pdf",
            package_size=size,
            package_storage_id=package_storage_id,
            package_sha256=package_sha256,
            package_mode=scenario.package_mode,
        )

    with httpx.Client(timeout=30.0) as client:
        created = client.post(
            f"{base_url}/export-jobs",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "scopeType": "assignment",
                "scopeId": assignment_id,
                "exportType": "archive",
            },
        )
        if created.status_code != 200:
            raise RuntimeError(f"package export create failed with {created.status_code}")
        job_id = created.json()["id"]
        deadline = time.monotonic() + max(300.0, scenario.package_mib * 4.0)
        body: dict[str, Any] = {}
        while time.monotonic() < deadline:
            response = client.get(
                f"{base_url}/export-jobs/{job_id}",
                headers={"Authorization": f"Bearer {token}"},
            )
            if response.status_code != 200:
                raise RuntimeError(f"package export poll failed with {response.status_code}")
            body = response.json()
            if body.get("status") in {
                "succeeded",
                "partial",
                "failed",
                "cancelled",
                "expired",
            }:
                break
            time.sleep(0.25)
        else:
            raise RuntimeError("package export did not settle before timeout")
    reported_missing_count = body.get("missingCount")
    if not isinstance(reported_missing_count, int):
        raise RuntimeError("package export returned no integer missingCount")
    if scenario.package_mode == "complete":
        if body.get("status") != "succeeded" or reported_missing_count != 0:
            raise RuntimeError(
                "complete package export must succeed with zero missing files"
            )
    elif body.get("status") != "partial":
        raise RuntimeError("partial package fixture must produce a partial export")
    elif reported_missing_count != prepared["expectedSubmissionCount"] - 1:
        raise RuntimeError("partial package fixture missing count is unexpected")
    with httpx.Client(timeout=max(300.0, scenario.package_mib * 4.0)) as client:
        token_response = client.post(
            f"{base_url}/export-jobs/{job_id}/download-token",
            headers={"Authorization": f"Bearer {token}"},
        )
        if token_response.status_code != 200:
            raise RuntimeError(
                f"package export download token failed with {token_response.status_code}"
            )
        download_url = str(token_response.json()["url"]).removeprefix("/api")
        downloaded_path = work_dir / "tmp" / "capacity-package-download.zip"
        downloaded_bytes = 0
        with client.stream(
            "GET", f"{base_url}{download_url}"
        ) as download_response:
            if download_response.status_code != 200:
                raise RuntimeError(
                    f"package export download failed with {download_response.status_code}"
                )
            with open(downloaded_path, "wb") as archive_file:
                for chunk in download_response.iter_bytes():
                    if not chunk:
                        continue
                    downloaded_bytes += len(chunk)
                    archive_file.write(chunk)
    try:
        verification = _verify_package_archive(
            downloaded_path,
            storage,
            prepared["materialized"],
            expected_submission_count=prepared["expectedSubmissionCount"],
            reported_missing_count=reported_missing_count,
        )
    finally:
        try:
            downloaded_path.unlink()
        except OSError:
            pass
    if scenario.package_mode == "complete":
        if not verification["allExpectedAttachmentsPresent"]:
            raise RuntimeError("complete package export did not include the full roster")
        if verification["missingCount"] != 0:
            raise RuntimeError("complete package export unexpectedly reported missing files")
    return {
        "packageMode": scenario.package_mode,
        "inputBytes": size,
        "exportStatus": body.get("status"),
        "progress": body.get("progress"),
        "missingCount": reported_missing_count,
        "downloadable": body.get("downloadable"),
        "downloadedBytes": downloaded_bytes,
        **verification,
    }


def _telemetry_snapshot(base_url: str, admin_token: str) -> dict[str, Any]:
    with httpx.Client(timeout=10.0) as client:
        response = client.get(
            f"{base_url}/internal/observability",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        response.raise_for_status()
        body = response.json()
    return {
        "requests": body["requests"],
        "latencyMs": body["latencyMs"],
        "eventLoop": body["eventLoop"],
        "resources": body["resources"],
    }


def _write_report(report: dict[str, Any], report_path: Optional[str]) -> None:
    encoded = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
    print(encoded)
    if report_path:
        path = Path(report_path).expanduser().resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(encoded + "\n", encoding="utf-8")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=sorted(SCENARIOS), default=PROFILE_SMALL)
    parser.add_argument("--confirm-full", action="store_true")
    parser.add_argument("--report", help="optional JSON report path outside the work directory")
    parser.add_argument("--keep-work-dir", action="store_true")
    parser.add_argument("--work-root", default=tempfile.gettempdir())
    parser.add_argument("--classes", type=int)
    parser.add_argument("--students-per-class", type=int)
    parser.add_argument("--assignments-per-class", type=int)
    parser.add_argument("--read-concurrency", type=int)
    parser.add_argument("--read-requests", type=int)
    parser.add_argument("--read-duration-seconds", type=float)
    parser.add_argument("--uploads", type=int)
    parser.add_argument("--upload-mib", type=int)
    parser.add_argument("--fault-requests", type=int)
    parser.add_argument("--fault-block-seconds", type=float)
    parser.add_argument("--fault-timeout-seconds", type=float)
    parser.add_argument("--package-mib", type=int)
    parser.add_argument("--package-mode", choices=("complete", "partial"))
    return parser


def _scenario_from_args(args: argparse.Namespace) -> Scenario:
    scenario = SCENARIOS[args.profile]
    overrides = {
        "classes": args.classes,
        "students_per_class": args.students_per_class,
        "assignments_per_class": args.assignments_per_class,
        "read_concurrency": args.read_concurrency,
        "read_requests": args.read_requests,
        "read_duration_seconds": args.read_duration_seconds,
        "uploads": args.uploads,
        "upload_mib": args.upload_mib,
        "fault_requests": args.fault_requests,
        "fault_block_seconds": args.fault_block_seconds,
        "fault_timeout_seconds": args.fault_timeout_seconds,
        "package_mib": args.package_mib,
        "package_mode": args.package_mode,
    }
    updates = {key: value for key, value in overrides.items() if value is not None}
    scenario = replace(scenario, **updates)
    if min(
        scenario.classes,
        scenario.students_per_class,
        scenario.assignments_per_class,
        scenario.read_concurrency,
        scenario.read_requests,
        scenario.uploads,
        scenario.upload_mib,
        scenario.fault_requests,
    ) <= 0:
        raise ValueError("all scenario dimensions except package/fault seconds must be positive")
    if scenario.package_mib < 0:
        raise ValueError("package-mib cannot be negative")
    if scenario.read_duration_seconds < 0:
        raise ValueError("read-duration-seconds cannot be negative")
    return scenario


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    scenario = _scenario_from_args(args)
    if args.profile == PROFILE_FULL and not args.confirm_full:
        _write_report(
            {
                "profile": PROFILE_FULL,
                "status": "confirmation_required",
                "scenario": asdict(scenario),
                "message": "rerun with --confirm-full after checking disk, memory and time budget",
            },
            args.report,
        )
        return 2

    work_root = Path(args.work_root).expanduser().resolve()
    work_root.mkdir(parents=True, exist_ok=True)
    preflight = _preflight(scenario)
    work_dir = Path(tempfile.mkdtemp(prefix="file-upload-capacity-", dir=work_root))
    started_wall = datetime.now(timezone.utc)
    started = time.perf_counter()
    report: dict[str, Any] = {
        "schemaVersion": 1,
        "status": "running",
        "profile": args.profile,
        "measuredAt": started_wall.isoformat(),
        "platform": {
            "python": platform.python_version(),
            "system": platform.system(),
        },
        "scenario": asdict(scenario),
        "preflight": preflight,
        "isolation": {
            "temporaryWorkDirectory": True,
            "loopbackOnly": True,
            "externalServices": False,
            "dotenvRead": False,
        },
    }
    server = None
    server_thread = None
    socket_handle = None
    engine = None
    try:
        _configure_isolation(work_dir)
        seed = _seed_synthetic_data(work_dir, scenario)
        engine = seed["engine"]
        factory = seed["factory"]
        report["syntheticSeed"] = seed["counts"]

        from app.adapters.email_service import EmailService
        from app.api.deps import (
            get_email_service,
            get_repository,
            now_provider,
        )
        from app.main import create_app
        from app.repository import Repository
        from app.services.transfer_service import TransferLimits, get_transfer_limits

        async def discard_email(_recipient: str | None, _body: str) -> None:
            return None

        export_max_mib = max(
            DEFAULT_EXPORT_MAX_MIB, scenario.package_mib + 100
        )
        os.environ["EXPORT_MAX_MB"] = str(export_max_mib)
        report["exportLimits"] = {
            "environmentExportMaxMb": export_max_mib,
            "defaultExportMaxMb": DEFAULT_EXPORT_MAX_MIB,
            "differenceMb": export_max_mib - DEFAULT_EXPORT_MAX_MIB,
            "effectiveBytes": export_max_mib * MiB,
            "reason": (
                "synthetic payload plus 100 MiB overhead exceeds the default; "
                "the isolated tool raises the quota accordingly"
                if export_max_mib > DEFAULT_EXPORT_MAX_MIB
                else "synthetic payload plus overhead stays within the default quota"
            ),
        }
        app = create_app()

        def repository_dependency():
            session = factory()
            try:
                yield Repository(session)
            finally:
                session.close()

        limits = TransferLimits(
            max_files=10,
            total_bytes=550 * MiB,
            request_bytes=600 * MiB,
            chunk_size=MiB,
            storage_timeout_seconds=scenario.fault_timeout_seconds,
            upload_temp_dir=str(work_dir / "upload-tmp"),
            export_temp_dir=str(work_dir / "export-tmp"),
            export_max_bytes=export_max_mib * MiB,
            export_timeout_seconds=max(1800.0, scenario.package_mib * 2.0),
        )
        app.dependency_overrides[get_repository] = repository_dependency
        app.dependency_overrides[now_provider] = lambda: datetime.now(timezone.utc)
        app.dependency_overrides[get_email_service] = lambda: EmailService(
            sender=discard_email, timeout_seconds=0.1, max_retries=0
        )
        app.dependency_overrides[get_transfer_limits] = lambda: limits

        server, base_url, socket_handle, server_thread = _start_server(app)
        admin_token = _login_staff(factory, "capacity-admin")
        teacher_token = _login_staff(factory, "capacity-teacher")
        with ResourceMonitor(work_dir) as monitor:
            report["readLoad"] = _run_read_load(base_url, admin_token, scenario)
            report["uploadLoad"] = _run_uploads(
                base_url,
                factory,
                seed["students"],
                seed["assignment_by_class"],
                scenario,
            )
            report["faultInjection"] = _run_faults(
                app,
                base_url,
                factory,
                seed["students"],
                seed["assignment_by_class"],
                scenario,
                work_dir / "upload-tmp",
            )
            report["packageExport"] = _run_package_export(
                base_url,
                teacher_token,
                factory,
                seed["students"],
                seed["assignment_by_class"],
                scenario,
                work_dir,
            )
            report["telemetry"] = _telemetry_snapshot(base_url, admin_token)
        report["resources"] = {
            "peakRssMiB": round(monitor.peak_rss / MiB, 1),
            "peakWorkDirectoryMiB": round(monitor.peak_work_dir / MiB, 1),
            "finalRssMiB": (
                round(_rss_bytes() / MiB, 1) if _rss_bytes() is not None else None
            ),
            "tempDiskFreeMiB": (
                round(
                    os.statvfs(tempfile.gettempdir()).f_bavail
                    * os.statvfs(tempfile.gettempdir()).f_frsize
                    / MiB,
                    1,
                )
            ),
        }
        report["status"] = "succeeded"
    except Exception as exc:
        report["status"] = "failed"
        report["failure"] = {
            "type": type(exc).__name__,
            "message": "sanitized; inspect local diagnostic only",
        }
        print(f"capacity run failed: {type(exc).__name__}", file=sys.stderr)
    finally:
        if server is not None:
            server.should_exit = True
        if server_thread is not None:
            server_thread.join(timeout=20)
        if socket_handle is not None:
            socket_handle.close()
        if engine is not None:
            engine.dispose()
        report["elapsedSeconds"] = round(time.perf_counter() - started, 3)
        if not args.keep_work_dir:
            # Only the uniquely-created work directory owned by this process is removed.
            import shutil

            shutil.rmtree(work_dir, ignore_errors=True)
        else:
            report["workDirectoryRetained"] = True
        _write_report(report, args.report)
    return 0 if report.get("status") == "succeeded" else 1


if __name__ == "__main__":
    raise SystemExit(main())
