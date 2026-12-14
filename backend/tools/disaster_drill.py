#!/usr/bin/env python3
"""隔离的 PostgreSQL 16 + MinIO 与 SQLite + LocalDisk 灾备演练。

本工具只允许创建位于 ``/var/tmp`` 下的全新运行目录，并在该目录内启动唯一命名的
Docker 容器、MinIO 进程和应用进程。它不读取仓库 ``.env*``，不连接或覆盖现有业务
服务，也不会清理非本工具创建的资源。

PG 场景的数据流：

1. 显式复制源码到隔离目录，合成教师/学生/班级/课程/作业；
2. 通过真实 HTTP API 登录、提交多附件、创建排队导出任务和断点上传临时会话；
3. 停止源应用并在同一点执行 ``pg_dump``、列出 MinIO 版本并复制到内容寻址 blob；
4. 停止源 PostgreSQL/MinIO，隔离源目录；
5. 在全新 PostgreSQL 实例和全新版本化 bucket 中恢复，再由第二个应用副本启动；
6. 校验表计数、引用、每份附件摘要、历史会话、排队任务、临时会话、重新登录；
7. 重启应用，再次登录/下载，提交新附件并重新导出 ZIP。

SQLite 场景使用现有 ``python -m app.maintenance backup`` CLI，并验证损坏、缺件和
已存在目标拒绝。所有报告与日志只写运行目录，不记录密码、Bearer 令牌或连接串。

正式运行示例::

    backend/.venv/bin/python backend/tools/disaster_drill.py run \
      --repo /path/to/file_upload_system \
      --minio-binary /var/tmp/fus-minio-bootstrap/minio \
      --python /path/to/file_upload_system/backend/.venv/bin/python

MinIO 官方发行页当前不再直接提供 linux 二进制时，可按文档用官方 Go module 构建；
本工具只接收已存在的可执行文件，不自动下载依赖。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

try:
    import httpx
    from minio import Minio
    from minio.versioningconfig import VersioningConfig
    from minio.commonconfig import ENABLED
except Exception as exc:  # pragma: no cover - 运行时依赖缺失时的清晰错误
    print(f"disaster drill dependency error: {exc}", file=sys.stderr)
    raise

MiB = 1024 * 1024
_TERMINAL_EXPORT = {"succeeded", "partial", "failed", "cancelled", "expired"}


class DrillError(RuntimeError):
    """演练失败；调用方只输出脱敏后的可操作信息。"""


class BackupIntegrityError(DrillError):
    """备份不完整、被篡改或目标已存在。"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while True:
            block = source.read(MiB)
            if not block:
                return digest.hexdigest()
            digest.update(block)


def _sha256_tree(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        relative = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        digest.update(bytes.fromhex(_sha256_file(path)))
    return digest.hexdigest()


def _safe_relative(value: str) -> str:
    text = value.strip()
    if not text or text.startswith("/") or "\\" in text:
        raise BackupIntegrityError("对象键不是安全相对路径")
    parts = text.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise BackupIntegrityError("对象键包含不安全路径片段")
    return text


def _json_write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as target:
        json.dump(value, target, ensure_ascii=False, indent=2, sort_keys=True)
        target.write("\n")
        target.flush()
        os.fsync(target.fileno())
    os.replace(temporary, path)


def _json_read(path: Path) -> Any:
    with path.open(encoding="utf-8") as source:
        return json.load(source)


def _port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _port_open(port: int, timeout: float = 0.3) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        return client.connect_ex(("127.0.0.1", int(port))) == 0


def _wait_http(url: str, timeout: float = 90.0, *, expected: Iterable[int] = (200,)) -> None:
    allowed = set(expected)
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        try:
            response = httpx.get(url, timeout=2.0, trust_env=False)
            last = f"HTTP {response.status_code}"
            if response.status_code in allowed:
                return
        except Exception as exc:
            last = type(exc).__name__
        time.sleep(0.2)
    raise DrillError(f"等待端点就绪超时：{url} ({last})")


def _redact(text: str, secrets_to_hide: Iterable[str]) -> str:
    result = text
    for secret in sorted({s for s in secrets_to_hide if s}, key=len, reverse=True):
        result = result.replace(secret, "<redacted>")
        result = result.replace(secret.replace("/", "%2F"), "<redacted>")
    return result


def _display_command(command: Iterable[str]) -> list[str]:
    """Avoid writing inline Python programs or other large arguments to events."""
    values = [str(part) for part in command]
    displayed: list[str] = []
    inline = False
    for value in values:
        if inline:
            displayed.append("<inline-python>")
            inline = False
            continue
        if value == "-c" and len(displayed) >= 1 and Path(displayed[-1]).name.startswith("python"):
            displayed.append(value)
            inline = True
            continue
        displayed.append(value[:240])
    return displayed


def validate_evidence_root(path: Path) -> Path:
    """确保工具只操作自己创建的全新 ``/var/tmp`` 目录。"""
    candidate = path.expanduser().absolute()
    base = Path("/var/tmp").resolve()
    if candidate.parent != base:
        raise DrillError("演练目录必须是 /var/tmp 的直接子目录")
    if candidate.exists():
        raise DrillError("演练目录已存在；拒绝覆盖")
    candidate.mkdir(parents=False, mode=0o700)
    return candidate


def _new_run_root(explicit: Optional[str]) -> Path:
    if explicit:
        return validate_evidence_root(Path(explicit))
    return validate_evidence_root(
        Path("/var/tmp") / f"fus-disaster-drill.{uuid.uuid4().hex[:12]}"
    )


@dataclass
class CommandResult:
    returncode: int
    output: str


class Drill:
    def __init__(
        self,
        *,
        repo: Path,
        python: Path,
        minio_binary: Path,
        keep_resources: bool,
        root: Path,
    ) -> None:
        self.repo = repo.resolve()
        self.backend = self.repo / "backend"
        self.python = python.expanduser().absolute()
        self.minio_binary = minio_binary.resolve()
        self.keep_resources = keep_resources
        self.root = root
        self.run_id = root.name.rsplit(".", 1)[-1]
        self.started = _utc_now()
        self.t0 = time.monotonic()
        self.timestamps: dict[str, str] = {"started": self.started}
        self.containers: list[str] = []
        self.processes: list[subprocess.Popen[str]] = []
        self.secrets_to_hide: set[str] = set()
        self.report: dict[str, Any] = {
            "format": "fus-disaster-drill-v1",
            "runId": self.run_id,
            "startedAt": self.started,
            "warnings": [],
            "limitations": [],
            "postgresqlMinio": {},
            "sqliteLocalDisk": {},
        }
        self._initial_env = self._clean_env()
        self._current_section = "bootstrap"

    def _clean_env(self) -> dict[str, str]:
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("DATABASE_", "MINIO_", "SMTP_", "AUTH_"))
        }
        env.update(
            {
                "PYTHONNOUSERSITE": "1",
                "PYTHONUNBUFFERED": "1",
                "TZ": "Asia/Shanghai",
            }
        )
        return env

    def _log(self, message: str, **extra: Any) -> None:
        payload = {"at": _utc_now(), "section": self._current_section, "message": message}
        payload.update(extra)
        line = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with (self.root / "events.jsonl").open("a", encoding="utf-8") as target:
            target.write(line + "\n")
            target.flush()

    def _run(
        self,
        command: list[str],
        *,
        cwd: Optional[Path] = None,
        env: Optional[Mapping[str, str]] = None,
        input_bytes: Optional[bytes] = None,
        timeout: float = 180.0,
        check: bool = True,
        log_name: Optional[str] = None,
    ) -> CommandResult:
        full_env = dict(self._initial_env)
        if env:
            full_env.update(env)
        completed = subprocess.run(
            command,
            cwd=str(cwd or self.root),
            env=full_env,
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        )
        output = _redact(completed.stdout.decode("utf-8", errors="replace"), self.secrets_to_hide)
        if log_name:
            (self.root / "logs" / log_name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / "logs" / log_name).write_text(output, encoding="utf-8")
        self._log(
            "command finished",
            command=_display_command(command[:8]),
            returncode=completed.returncode,
        )
        if check and completed.returncode != 0:
            raise DrillError(f"命令失败（退出码 {completed.returncode}）：{output[-4000:]}")
        return CommandResult(completed.returncode, output)

    def _copy_backend(self, name: str) -> Path:
        target = self.root / name
        if target.exists():
            raise DrillError(f"应用副本目录已存在：{target}")
        target.mkdir(parents=True, mode=0o700)
        shutil.copytree(
            self.backend / "app",
            target / "app",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".env", ".env.*"),
        )
        shutil.copy2(self.backend / "pyproject.toml", target / "pyproject.toml")
        generated = list(target.rglob(".env*"))
        if generated:
            raise DrillError("隔离源码副本意外包含 .env 文件")
        return target

    def _wait_process_http(self, process: subprocess.Popen[str], url: str, timeout: float = 90.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise DrillError(f"后台进程提前退出：returncode={process.returncode}")
            try:
                response = httpx.get(url, timeout=2.0, trust_env=False)
                if response.status_code == 200:
                    return
            except Exception:
                pass
            time.sleep(0.2)
        raise DrillError(f"后台进程未在期限内就绪：{url}")

    def _start_process(
        self,
        command: list[str],
        *,
        env: Mapping[str, str],
        log_name: str,
        cwd: Optional[Path] = None,
    ) -> subprocess.Popen[str]:
        log_path = self.root / "logs" / log_name
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handle = log_path.open("w", encoding="utf-8")
        process = subprocess.Popen(
            command,
            cwd=str(cwd or self.root),
            env={**self._initial_env, **env},
            stdout=handle,
            stderr=subprocess.STDOUT,
            text=True,
        )
        # Keep the handle alive for the process lifetime.
        setattr(process, "_drill_log_handle", handle)
        self.processes.append(process)
        self._log("process started", command=_display_command(command[:8]), pid=process.pid)
        return process

    def _stop_process(self, process: subprocess.Popen[str], timeout: float = 25.0) -> None:
        if process.poll() is not None:
            return
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)

    def _docker(
        self,
        *args: str,
        check: bool = True,
        timeout: float = 180.0,
        env: Optional[Mapping[str, str]] = None,
        input_bytes: Optional[bytes] = None,
        log_name: Optional[str] = None,
    ) -> CommandResult:
        return self._run(
            ["docker", *args],
            check=check,
            timeout=timeout,
            env=env,
            input_bytes=input_bytes,
            log_name=log_name,
        )

    def _start_postgres(self, role: str, data_dir: Path) -> dict[str, Any]:
        name = f"fus-drill-{role}-{self.run_id}"
        password = secrets.token_urlsafe(32)
        user = "fusdrill"
        database = "fusdrill"
        self.secrets_to_hide.add(password)
        self._docker(
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "--label",
            f"com.fus.disaster-drill={self.run_id}",
            "--label",
            f"com.fus.role={role}-postgres",
            "-e",
            "POSTGRES_USER",
            "-e",
            "POSTGRES_PASSWORD",
            "-e",
            "POSTGRES_DB",
            "-p",
            "127.0.0.1::5432",
            "-v",
            f"{data_dir.resolve()}:/var/lib/postgresql/data",
            "postgres:16-alpine",
            env={
                "POSTGRES_USER": user,
                "POSTGRES_PASSWORD": password,
                "POSTGRES_DB": database,
            },
            log_name=f"{role}-postgres-run.txt",
        )
        self.containers.append(name)
        port_result = self._docker("port", name, "5432/tcp", log_name=f"{role}-postgres-port.txt")
        match = re.search(r"127\.0\.0\.1:(\d+)", port_result.output)
        if not match:
            raise DrillError("无法解析 PostgreSQL 动态端口")
        port = int(match.group(1))
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            ready = self._docker(
                "exec",
                "-e",
                "PGPASSWORD",
                name,
                "pg_isready",
                "-h",
                "127.0.0.1",
                "-U",
                user,
                "-d",
                database,
                env={"PGPASSWORD": password},
                check=False,
                timeout=10,
            )
            if ready.returncode == 0:
                break
            time.sleep(0.3)
        else:
            raise DrillError("PostgreSQL 未就绪")
        image = self._docker(
            "inspect", "--format", "{{.Id}}", "postgres:16-alpine", log_name=f"{role}-postgres-image.txt"
        ).output.strip()
        return {
            "container": name,
            "port": port,
            "user": user,
            "database": database,
            "password": password,
            "dataDir": str(data_dir),
            "image": "postgres:16-alpine",
            "imageId": image,
        }

    def _psql(self, pg: Mapping[str, Any], sql: str, *, database: Optional[str] = None, timeout: float = 60) -> str:
        result = self._docker(
            "exec",
            "-e",
            "PGPASSWORD",
            str(pg["container"]),
            "psql",
            "-X",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            str(pg["user"]),
            "-d",
            database or str(pg["database"]),
            "-At",
            "-c",
            sql,
            env={"PGPASSWORD": str(pg["password"])},
            timeout=timeout,
            check=False,
        )
        if result.returncode != 0:
            raise DrillError(f"psql 失败：{result.output[-1500:]}")
        return result.output.strip()

    def _start_minio(self, role: str) -> dict[str, Any]:
        if not self.minio_binary.is_file() or not os.access(self.minio_binary, os.X_OK):
            raise DrillError("MinIO 可执行文件不存在或不可执行")
        data_dir = self.root / f"{role}-minio-data"
        data_dir.mkdir(mode=0o700)
        port = _port()
        access_key = f"drill-{secrets.token_hex(10)}"
        secret_key = secrets.token_urlsafe(32)
        self.secrets_to_hide.update({access_key, secret_key})
        env = {"MINIO_ROOT_USER": access_key, "MINIO_ROOT_PASSWORD": secret_key}
        process = self._start_process(
            [
                str(self.minio_binary),
                "server",
                str(data_dir),
                "--address",
                f"127.0.0.1:{port}",
                "--console-address",
                "127.0.0.1:0",
            ],
            env=env,
            log_name=f"{role}-minio.log",
        )
        self._wait_process_http(process, f"http://127.0.0.1:{port}/minio/health/live")
        return {
            "process": process,
            "dataDir": str(data_dir),
            "port": port,
            "endpoint": f"127.0.0.1:{port}",
            "accessKey": access_key,
            "secretKey": secret_key,
        }

    def _minio_client(self, minio: Mapping[str, Any]) -> Minio:
        return Minio(
            str(minio["endpoint"]),
            access_key=str(minio["accessKey"]),
            secret_key=str(minio["secretKey"]),
            secure=False,
        )

    def _minio_create_bucket(self, minio: Mapping[str, Any], bucket: str) -> Minio:
        client = self._minio_client(minio)
        if client.bucket_exists(bucket):
            raise BackupIntegrityError("目标 bucket 已存在；拒绝覆盖")
        client.make_bucket(bucket)
        client.set_bucket_versioning(bucket, VersioningConfig(ENABLED))
        if client.get_bucket_versioning(bucket).status != "Enabled":
            raise DrillError("MinIO bucket 版本化未启用")
        return client

    def _seed(self, app_dir: Path, database_url: str, *, label: str) -> dict[str, str]:
        teacher_password = secrets.token_urlsafe(24)
        student_password = secrets.token_urlsafe(24)
        self.secrets_to_hide.update({teacher_password, student_password})
        script = r'''
import json, os
from datetime import datetime, timedelta
from app.db import create_all, create_db_engine, create_session_factory
from app.repository import Repository
from app.services.password_service import hash_password

engine = create_db_engine(os.environ["DRILL_DATABASE_URL"])
create_all(engine)
session = create_session_factory(engine)()
repo = Repository(session)
try:
    with repo.transaction():
        teacher = repo.create_user(
            role="teacher", account="drill-teacher", name="演练教师",
            email=None, password=hash_password(os.environ["DRILL_TEACHER_PASSWORD"]),
        )
        clazz = repo.create_class(
            school="灾备演练合成大学", grade="2026", major="容灾工程",
            teacher_id=teacher.id,
        )
        course = repo.create_course(
            semester="2026秋", name="灾备恢复课程", class_id=clazz.id,
            teacher_id=teacher.id,
        )
        assignment = repo.create_assignment(
            title="多附件恢复测试", content="仅用于隔离演练", course_id=course.id,
            allowed_extensions=[".pdf"], max_file_size_mb=5,
            deadline=datetime.now() + timedelta(days=7),
        )
        student = repo.create_user(
            role="student", account="drill-student", name="演练学生", email=None,
            password=hash_password(os.environ["DRILL_STUDENT_PASSWORD"]),
            student_id="drill-student", class_id=clazz.id,
        )
        student.email_verified = True
    print(json.dumps({
        "school": clazz.school,
        "teacherAccount": teacher.account,
        "studentId": student.student_id,
        "classId": clazz.id,
        "courseId": course.id,
        "assignmentId": assignment.id,
        "teacherDbId": teacher.id,
        "studentDbId": student.id,
    }, ensure_ascii=False))
finally:
    session.close()
    engine.dispose()
'''
        py_paths = [str(app_dir)]
        psycopg_path = os.getenv("FUS_PSYCOPG_PATH", "/tmp/fus-psycopg.wTSESl")
        if Path(psycopg_path).is_dir():
            py_paths.append(psycopg_path)
        env = {
            "PYTHONPATH": os.pathsep.join(py_paths),
            "DRILL_DATABASE_URL": database_url,
            "DRILL_TEACHER_PASSWORD": teacher_password,
            "DRILL_STUDENT_PASSWORD": student_password,
        }
        result = self._run(
            [str(self.python), "-c", script],
            cwd=app_dir,
            env=env,
            timeout=120,
            log_name=f"{label}-seed.txt",
        )
        payload = json.loads(result.output.strip().splitlines()[-1])
        payload["teacherPassword"] = teacher_password
        payload["studentPassword"] = student_password
        return payload

    def _app_env(
        self,
        *,
        database_url: str,
        storage_backend: str,
        work_dir: Path,
        auth_secret: str,
        minio: Optional[Mapping[str, Any]] = None,
        bucket: Optional[str] = None,
        inline_export: bool,
    ) -> dict[str, str]:
        work_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        env = {
            "APP_ENV": "prod",
            "DATABASE_URL": database_url,
            "AUTH_SECRET_KEY": auth_secret,
            "STORAGE_BACKEND": storage_backend,
            "UPLOAD_TEMP_DIR": str(work_dir / "upload-tmp"),
            "EXPORT_TEMP_DIR": str(work_dir / "export-tmp"),
            "EXPORT_JOB_DIR": str(work_dir / "export-jobs"),
            "MAINTENANCE_STATE_DIR": str(work_dir / "maintenance"),
            "SMTP_HOST": "127.0.0.1",
            "SMTP_PORT": "1",
            "SMTP_TLS": "none",
            "SMTP_USE_TLS": "false",
            "EXPORT_JOB_INLINE_WORKER": "true" if inline_export else "false",
            "STORAGE_TIMEOUT_SECONDS": "10",
            "SUBMISSION_MAX_FILES": "10",
            "SUBMISSION_MAX_TOTAL_MB": "50",
            "SUBMISSION_MAX_REQUEST_MB": "64",
            "EXPORT_MAX_MB": "64",
            "CORS_ORIGINS": "http://127.0.0.1",
        }
        psycopg_path = Path(os.getenv("FUS_PSYCOPG_PATH", "/tmp/fus-psycopg.wTSESl"))
        if psycopg_path.is_dir():
            env["PYTHONPATH"] = str(psycopg_path)
        if minio is not None:
            env.update(
                {
                    "MINIO_ENDPOINT": str(minio["endpoint"]),
                    "MINIO_ACCESS_KEY": str(minio["accessKey"]),
                    "MINIO_SECRET_KEY": str(minio["secretKey"]),
                    "MINIO_BUCKET": str(bucket),
                    "MINIO_SECURE": "false",
                    "MINIO_NETWORK_TIMEOUT_SECONDS": "10",
                }
            )
        else:
            env["STORAGE_DIR"] = str(work_dir / "local-storage")
        return env

    def _start_app(self, app_dir: Path, env: Mapping[str, str], *, log_name: str) -> dict[str, Any]:
        port = _port()
        process = self._start_process(
            [
                str(self.python),
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
            ],
            env=env,
            log_name=log_name,
            cwd=app_dir,
        )
        base_url = f"http://127.0.0.1:{port}"
        self._wait_process_http(process, f"{base_url}/health", timeout=90)
        return {"process": process, "port": port, "baseUrl": base_url}

    def _api_client(self, app: Mapping[str, Any]) -> httpx.Client:
        return httpx.Client(base_url=str(app["baseUrl"]), timeout=60.0, trust_env=False)

    @staticmethod
    def _captcha_text(image_data_url: str) -> tuple[str, str]:
        prefix = "data:image/svg+xml;base64,"
        if not image_data_url.startswith(prefix):
            raise DrillError("验证码不是预期的 SVG data URL")
        svg = base64.b64decode(image_data_url[len(prefix) :]).decode("utf-8")
        text = "".join(re.findall(r">([^<>])</text>", svg))
        if len(text) != 4:
            raise DrillError("无法从合成验证码 SVG 提取四位字符")
        return svg, text

    def _login(
        self,
        client: httpx.Client,
        scene: Mapping[str, str],
        *,
        role: str,
    ) -> tuple[dict[str, Any], str]:
        if role == "teacher":
            response = client.post(
                "/auth/login/teacher",
                json={
                    "account": scene["teacherAccount"],
                    "password": scene["teacherPassword"],
                },
            )
        elif role == "student":
            captcha = client.get("/auth/captcha")
            captcha.raise_for_status()
            captcha_payload = captcha.json()
            _svg, text = self._captcha_text(captcha_payload["image"])
            response = client.post(
                "/auth/login/student",
                json={
                    "school": scene["school"],
                    "studentId": scene["studentId"],
                    "password": scene["studentPassword"],
                    "captchaId": captcha_payload["captchaId"],
                    "captcha": text,
                },
            )
        else:
            raise DrillError("未知登录角色")
        if response.status_code != 200:
            raise DrillError(f"{role} 登录失败：HTTP {response.status_code} {response.text[:1000]}")
        payload = response.json()
        token = payload.get("access_token")
        if not isinstance(token, str) or not token:
            raise DrillError(f"{role} 登录响应缺少 access_token")
        self.secrets_to_hide.add(token)
        return payload, token

    @staticmethod
    def _auth(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def _submit(
        self,
        client: httpx.Client,
        scene: Mapping[str, str],
        token: str,
        files: list[tuple[str, bytes]],
        *,
        comment: str,
    ) -> dict[str, Any]:
        multipart = []
        for name, content in files:
            multipart.append(("files", (name, content, "application/pdf")))
        response = client.post(
            f"/assignments/{scene['assignmentId']}/submissions",
            headers=self._auth(token),
            files=multipart,
            data={
                "comment": comment,
                "operationId": f"drill-{uuid.uuid4().hex}",
            },
        )
        if response.status_code != 200:
            raise DrillError(f"提交失败：HTTP {response.status_code} {response.text[:1500]}")
        payload = response.json()
        if len(payload.get("files", [])) != len(files):
            raise DrillError("提交回执的附件数量不一致")
        expected = [(name, _sha256_bytes(content), len(content)) for name, content in files]
        actual = [
            (item.get("name"), item.get("sha256"), item.get("size"))
            for item in payload.get("files", [])
        ]
        if expected != actual:
            raise DrillError("提交回执文件名、摘要或字节数不一致")
        return payload

    def _download_and_verify(
        self,
        client: httpx.Client,
        token: str,
        submission: Mapping[str, Any],
        expected: Mapping[str, tuple[str, int]],
    ) -> list[dict[str, Any]]:
        checks: list[dict[str, Any]] = []
        for item in submission.get("files", []):
            storage_id = str(item.get("storageId") or "")
            name = str(item.get("name") or "")
            response = client.get(
                f"/submissions/{submission['id']}/file",
                params={"storageId": storage_id},
                headers=self._auth(token),
            )
            if response.status_code != 200:
                raise DrillError(f"附件下载失败：{name} HTTP {response.status_code}")
            digest = _sha256_bytes(response.content)
            expected_digest, expected_size = expected[name]
            if len(response.content) != expected_size or digest != expected_digest:
                raise DrillError(f"附件下载摘要不一致：{name}")
            checks.append(
                {"name": name, "bytes": len(response.content), "sha256": digest, "downloadStatus": 200}
            )
        if len(checks) != len(expected):
            raise DrillError("附件下载数量不一致")
        return checks

    @staticmethod
    def _inspect_export_zip(
        archive_bytes: bytes,
        expected_files: Mapping[str, str],
    ) -> dict[str, Any]:
        """Verify attachment/control entries without counting controls as files."""
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
            bad = archive.testzip()
            if bad is not None:
                raise DrillError(f"导出 ZIP CRC 校验失败：{bad}")
            names = archive.namelist()
            manifests = [name for name in names if name.endswith("manifest.json")]
            if len(manifests) != 1:
                raise DrillError("导出 ZIP 缺少唯一的 manifest.json")
            manifest = json.loads(archive.read(manifests[0]))
            entries = manifest.get("files")
            if not isinstance(entries, list):
                raise DrillError("导出 manifest 缺少 files 数组")
            verified_entries: list[dict[str, Any]] = []
            attachments: dict[str, dict[str, Any]] = {}
            controls: list[dict[str, Any]] = []
            for raw_entry in entries:
                if not isinstance(raw_entry, dict):
                    raise DrillError("导出 manifest 条目格式错误")
                member = _safe_relative(str(raw_entry.get("path") or ""))
                if member not in names:
                    raise DrillError(f"导出 manifest 引用缺失成员：{member}")
                payload = archive.read(member)
                digest = _sha256_bytes(payload)
                if digest != raw_entry.get("sha256") or len(payload) != raw_entry.get("bytes"):
                    raise DrillError(f"导出成员字节数或摘要不一致：{member}")
                entry = dict(raw_entry)
                entry["path"] = member
                verified_entries.append(entry)
                kind = entry.get("kind")
                if kind:
                    controls.append(entry)
                    continue
                original_name = entry.get("originalName")
                if not isinstance(original_name, str) or not original_name:
                    raise DrillError("导出附件条目缺少 originalName")
                if original_name in attachments:
                    raise DrillError(f"导出附件名重复：{original_name}")
                attachments[original_name] = entry

            if set(attachments) != set(expected_files):
                raise DrillError(
                    "导出附件集合不一致："
                    f"expected={sorted(expected_files)} actual={sorted(attachments)}"
                )
            for name, expected_digest in expected_files.items():
                entry = attachments[name]
                if entry.get("sha256") != expected_digest:
                    raise DrillError(f"导出附件摘要不一致：{name}")

            status_controls = [entry for entry in controls if entry.get("kind") == "status_csv"]
            missing_controls = [
                entry for entry in controls if entry.get("kind") == "missing_manifest"
            ]
            if len(status_controls) != 1:
                raise DrillError("导出 ZIP 必须包含唯一提交状态 CSV")
            if len(missing_controls) != 1:
                raise DrillError("导出 ZIP 必须包含唯一缺失清单")
            missing_payload = json.loads(archive.read(str(missing_controls[0]["path"])))
            missing_count = int(missing_payload.get("count", -1))
            missing_items = missing_payload.get("items")
            if missing_count != 0 or missing_items != []:
                raise DrillError(f"导出存在缺件：count={missing_count}")

            return {
                "manifestPath": manifests[0],
                "manifestEntryCount": len(verified_entries),
                "attachmentCount": len(attachments),
                "expectedAttachmentCount": len(expected_files),
                "controlFileCount": len(controls),
                "missingCount": 0,
                "attachmentNames": sorted(attachments),
            }

    def _verify_export_zip(
        self,
        client: httpx.Client,
        token: str,
        assignment_id: str,
        expected_files: Mapping[str, str],
    ) -> dict[str, Any]:
        response = client.get(
            f"/assignments/{assignment_id}/submissions/export",
            headers=self._auth(token),
        )
        if response.status_code != 200:
            raise DrillError(f"导出 ZIP 失败：HTTP {response.status_code} {response.text[:1000]}")
        archive_bytes = response.content
        checklist = self._inspect_export_zip(archive_bytes, expected_files)
        archive_path = self.root / f"recovered-export-{uuid.uuid4().hex[:8]}.zip"
        archive_path.write_bytes(archive_bytes)
        return {
            "status": 200,
            "zipBytes": len(archive_bytes),
            "zipSha256": _sha256_bytes(archive_bytes),
            "archivePath": str(archive_path),
            **checklist,
        }

    def _snapshot_database_json(self, pg: Mapping[str, Any]) -> dict[str, Any]:
        sql = (
            "SELECT json_build_object("
            "'counts', json_build_object("
            "'users',(SELECT count(*) FROM users),"
            "'classes',(SELECT count(*) FROM classes),"
            "'courses',(SELECT count(*) FROM courses),"
            "'assignments',(SELECT count(*) FROM assignments),"
            "'submissions',(SELECT count(*) FROM submissions)"
            "),"
            "'submissions',(SELECT COALESCE(json_agg(json_build_object("
            "'id',id,'studentId',student_id,'assignmentId',assignment_id,'files',files"
            ")), '[]'::json) FROM submissions)"
            ");"
        )
        output = self._psql(pg, sql)
        return json.loads(output)

    def _table_counts(self, pg: Mapping[str, Any]) -> dict[str, int]:
        output = self._psql(
            pg,
            "SELECT json_build_object("
            "'users',(SELECT count(*) FROM users),"
            "'classes',(SELECT count(*) FROM classes),"
            "'courses',(SELECT count(*) FROM courses),"
            "'assignments',(SELECT count(*) FROM assignments),"
            "'submissions',(SELECT count(*) FROM submissions))::text;",
        )
        return {key: int(value) for key, value in json.loads(output).items()}

    def _pg_dump(self, pg: Mapping[str, Any], destination: Path) -> dict[str, Any]:
        destination.parent.mkdir(parents=True, exist_ok=True)
        env = {**self._initial_env, "PGPASSWORD": str(pg["password"])}
        command = [
            "docker",
            "exec",
            "-e",
            "PGPASSWORD",
            str(pg["container"]),
            "pg_dump",
            "-U",
            str(pg["user"]),
            "-d",
            str(pg["database"]),
            "--format=custom",
            "--no-owner",
            "--no-acl",
            "--compress=6",
            "--verbose",
        ]
        started = _utc_now()
        with destination.open("wb") as output:
            completed = subprocess.run(
                command,
                env=env,
                stdout=output,
                stderr=subprocess.PIPE,
                check=False,
            )
        diagnostic = _redact(completed.stderr.decode("utf-8", "replace"), self.secrets_to_hide)
        (self.root / "logs" / "source-pg_dump.stderr.txt").write_text(diagnostic, encoding="utf-8")
        if completed.returncode != 0:
            raise DrillError(f"pg_dump 失败：{diagnostic[-2000:]}")
        return {
            "startedAt": started,
            "finishedAt": _utc_now(),
            "bytes": destination.stat().st_size,
            "sha256": _sha256_file(destination),
            "format": "custom",
            "pgDumpVersion": self._docker(
                "exec", str(pg["container"]), "pg_dump", "--version"
            ).output.strip(),
        }

    @staticmethod
    def _is_latest(value: object) -> bool:
        return str(value).strip().lower() == "true"

    def _snapshot_minio(self, minio: Mapping[str, Any], bucket: str, backup: Path) -> dict[str, Any]:
        client = self._minio_client(minio)
        versioning = client.get_bucket_versioning(bucket).status
        if versioning != "Enabled":
            raise DrillError("源 bucket 未开启版本化")
        objects: list[dict[str, Any]] = []
        blobs = backup / "objects" / "blobs"
        blobs.mkdir(parents=True, exist_ok=True, mode=0o700)
        for list_sequence, item in enumerate(
            client._list_objects(bucket, include_version=True)
        ):
            version_id = getattr(item, "version_id", None) or "null"
            key = _safe_relative(str(item.object_name))
            entry: dict[str, Any] = {
                "key": key,
                "versionId": version_id,
                "listSequence": list_sequence,
                "isLatest": self._is_latest(getattr(item, "is_latest", None)),
                "isDeleteMarker": bool(getattr(item, "is_delete_marker", False)),
                "lastModified": item.last_modified.isoformat() if item.last_modified else None,
                "bytes": int(item.size or 0),
            }
            if not entry["isDeleteMarker"]:
                response = client.get_object(bucket, key, version_id=str(item.version_id))
                try:
                    payload = response.read()
                finally:
                    response.close()
                    response.release_conn()
                digest = _sha256_bytes(payload)
                if len(payload) != entry["bytes"]:
                    raise DrillError(f"MinIO 版本读取字节数不一致：{key}")
                blob = blobs / digest
                if not blob.exists():
                    blob.write_bytes(payload)
                entry.update({"sha256": digest, "blob": f"objects/blobs/{digest}"})
            objects.append(entry)

        grouped: dict[str, list[dict[str, Any]]] = {}
        for item in objects:
            grouped.setdefault(str(item["key"]), []).append(item)
        for key, versions in grouped.items():
            versions.sort(
                key=lambda item: (
                    str(item.get("lastModified") or ""),
                    int(item.get("listSequence") or 0),
                )
            )
            latest = [item for item in versions if item["isLatest"]]
            if len(latest) != 1:
                raise DrillError(f"源对象最新版本标记异常：{key}")
            for order, item in enumerate(versions):
                item["keyVersionOrder"] = order

        manifest = {
            "format": "fus-minio-version-snapshot-v1",
            "createdAt": _utc_now(),
            "bucket": bucket,
            "versioning": versioning,
            "objectVersionCount": len(objects),
            "nonDeleteVersionCount": sum(not item["isDeleteMarker"] for item in objects),
            "deleteMarkerCount": sum(item["isDeleteMarker"] for item in objects),
            "objects": objects,
        }
        _json_write(backup / "object-manifest.json", manifest)
        return manifest

    @staticmethod
    def _verify_object_backup(backup: Path) -> dict[str, Any]:
        manifest_path = backup / "object-manifest.json"
        if not manifest_path.is_file():
            raise BackupIntegrityError("对象备份缺少 object-manifest.json")
        manifest = _json_read(manifest_path)
        if manifest.get("format") != "fus-minio-version-snapshot-v1":
            raise BackupIntegrityError("对象备份格式不支持")
        if manifest.get("versioning") != "Enabled":
            raise BackupIntegrityError("对象备份不是版本化快照")
        objects = manifest.get("objects")
        if not isinstance(objects, list):
            raise BackupIntegrityError("对象版本清单格式错误")
        checked = 0
        total = 0
        seen: set[tuple[str, str]] = set()
        grouped: dict[str, list[dict[str, Any]]] = {}
        for item in objects:
            if not isinstance(item, dict):
                raise BackupIntegrityError("对象版本条目的格式错误")
            key = _safe_relative(str(item.get("key")))
            version_id = str(item.get("versionId") or "")
            if not version_id:
                raise BackupIntegrityError("对象版本缺少 versionId")
            identity = (key, version_id)
            if identity in seen:
                raise BackupIntegrityError("对象版本清单包含重复键")
            seen.add(identity)
            if not isinstance(item.get("isLatest"), bool):
                raise BackupIntegrityError("对象版本 isLatest 必须是布尔值")
            order = item.get("keyVersionOrder")
            if not isinstance(order, int) or order < 0:
                raise BackupIntegrityError("对象版本缺少稳定顺序")
            grouped.setdefault(key, []).append(item)
            if item.get("isDeleteMarker"):
                if int(item.get("bytes") or 0) != 0:
                    raise BackupIntegrityError("delete marker 字节数必须为 0")
                continue
            declared_bytes = item.get("bytes")
            if not isinstance(declared_bytes, int) or declared_bytes < 0:
                raise BackupIntegrityError(f"对象版本声明字节数无效：{key}")
            relative = str(item.get("blob") or "")
            if not relative.startswith("objects/blobs/"):
                raise BackupIntegrityError("对象 blob 路径不在允许目录")
            try:
                path = (backup / relative).resolve(strict=True)
            except FileNotFoundError as exc:
                raise BackupIntegrityError(f"对象版本缺件：{key}") from exc
            if backup.resolve() not in path.parents or path.is_symlink():
                raise BackupIntegrityError("对象 blob 路径越界")
            if path.stat().st_size != declared_bytes:
                raise BackupIntegrityError(f"对象 blob 实际字节数不一致：{key}")
            digest = _sha256_file(path)
            if digest != item.get("sha256") or digest != path.name:
                raise BackupIntegrityError(f"对象版本摘要不一致：{key}")
            checked += 1
            total += declared_bytes
        later: dict[str, Any] = {}
        for key, versions in grouped.items():
            orders = sorted(int(item["keyVersionOrder"]) for item in versions)
            if orders != list(range(len(versions))):
                raise BackupIntegrityError(f"对象版本顺序不连续：{key}")
            latest = [item for item in versions if item["isLatest"]]
            if len(latest) != 1:
                raise BackupIntegrityError(f"对象最新版本标记异常：{key}")
            later[key] = {
                "versionId": latest[0]["versionId"],
                "isDeleteMarker": bool(latest[0].get("isDeleteMarker")),
                "bytes": int(latest[0].get("bytes") or 0),
                "sha256": latest[0].get("sha256"),
            }
        if manifest.get("objectVersionCount") not in (None, len(seen)):
            raise BackupIntegrityError("对象版本总数与清单不一致")
        if manifest.get("deleteMarkerCount") not in (
            None,
            sum(bool(item.get("isDeleteMarker")) for item in objects),
        ):
            raise BackupIntegrityError("delete marker 数量与清单不一致")
        return {
            "verified": True,
            "objectVersionCount": len(seen),
            "blobCount": checked,
            "blobBytes": total,
            "deleteMarkerCount": sum(
                bool(item.get("isDeleteMarker")) for item in objects
            ),
            "latestStates": later,
        }

    @staticmethod
    def _preflight_pg_restore(backup: Path) -> dict[str, Any]:
        """Verify every restore input before a target receives any write."""
        backup = backup.resolve()
        manifest_path = backup / "manifest.json"
        if not manifest_path.is_file():
            raise BackupIntegrityError("备份缺少 manifest.json")
        manifest = _json_read(manifest_path)
        if manifest.get("format") != "fus-postgres-minio-half-point-backup-v1":
            raise BackupIntegrityError("备份总清单格式不支持")

        def checked_file(relative: object, expected_bytes: object, expected_sha: object, label: str) -> Path:
            safe = _safe_relative(str(relative or ""))
            try:
                path = (backup / safe).resolve(strict=True)
            except FileNotFoundError as exc:
                raise BackupIntegrityError(f"{label}缺件") from exc
            if backup not in path.parents or path.is_symlink():
                raise BackupIntegrityError(f"{label}路径越界")
            if not isinstance(expected_bytes, int) or path.stat().st_size != expected_bytes:
                raise BackupIntegrityError(f"{label}实际字节数不一致")
            if not isinstance(expected_sha, str) or _sha256_file(path) != expected_sha.lower():
                raise BackupIntegrityError(f"{label}摘要不一致")
            return path

        database = manifest.get("database")
        objects_meta = manifest.get("objects")
        if not isinstance(database, dict) or not isinstance(objects_meta, dict):
            raise BackupIntegrityError("备份总清单缺少数据库或对象段")
        dump_path = checked_file(
            database.get("path"),
            database.get("bytes"),
            database.get("sha256"),
            "database.dump",
        )
        snapshot_path = checked_file(
            database.get("snapshotPath"),
            database.get("snapshotBytes"),
            database.get("snapshotSha256"),
            "database-snapshot.json",
        )
        object_manifest_path = checked_file(
            objects_meta.get("manifestPath"),
            objects_meta.get("manifestBytes"),
            objects_meta.get("manifestSha256"),
            "object-manifest.json",
        )
        if object_manifest_path.name != "object-manifest.json":
            raise BackupIntegrityError("对象 manifest 路径名称不符")
        object_verify = Drill._verify_object_backup(backup)
        object_manifest = _json_read(object_manifest_path)
        if objects_meta.get("objectVersionCount") != object_verify["objectVersionCount"]:
            raise BackupIntegrityError("总清单对象版本数与对象清单不一致")
        if objects_meta.get("blobCount") != object_verify["blobCount"]:
            raise BackupIntegrityError("总清单 blob 数与对象清单不一致")
        if objects_meta.get("blobBytes") != object_verify["blobBytes"]:
            raise BackupIntegrityError("总清单 blob 字节数与对象清单不一致")

        snapshot = _json_read(snapshot_path)
        submissions = snapshot.get("submissions")
        if not isinstance(submissions, list):
            raise BackupIntegrityError("数据库快照缺少提交引用")
        referenced: dict[str, dict[str, Any]] = {}
        for submission in submissions:
            if not isinstance(submission, dict) or not isinstance(submission.get("files"), list):
                raise BackupIntegrityError("数据库快照提交引用格式错误")
            for item in submission["files"]:
                if not isinstance(item, dict):
                    raise BackupIntegrityError("数据库快照附件条目格式错误")
                storage_id = _safe_relative(str(item.get("storageId") or ""))
                digest = item.get("sha256")
                size = item.get("size")
                if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
                    raise BackupIntegrityError(f"附件引用缺少有效 SHA-256：{storage_id}")
                if not isinstance(size, int) or size < 0:
                    raise BackupIntegrityError(f"附件引用字节数无效：{storage_id}")
                latest = object_verify["latestStates"].get(storage_id)
                if latest is None or latest["isDeleteMarker"]:
                    raise BackupIntegrityError(f"数据库引用对象不是最新数据版本：{storage_id}")
                if latest.get("sha256") != digest.lower() or latest.get("bytes") != size:
                    raise BackupIntegrityError(f"数据库引用摘要/字节数与对象不一致：{storage_id}")
                referenced[storage_id] = {
                    "bytes": size,
                    "sha256": digest.lower(),
                }
        if objects_meta.get("referencedStorageIdCount") not in (None, len(referenced)):
            raise BackupIntegrityError("总清单引用数与数据库快照不一致")
        if len(object_manifest.get("objects", [])) != object_verify["objectVersionCount"]:
            raise BackupIntegrityError("对象 manifest 条目数不一致")
        return {
            "verified": True,
            "manifestSha256": _sha256_file(manifest_path),
            "dump": {
                "path": str(dump_path),
                "bytes": dump_path.stat().st_size,
                "sha256": _sha256_file(dump_path),
            },
            "snapshot": {
                "path": str(snapshot_path),
                "bytes": snapshot_path.stat().st_size,
                "sha256": _sha256_file(snapshot_path),
            },
            "objectManifest": {
                "path": str(object_manifest_path),
                "bytes": object_manifest_path.stat().st_size,
                "sha256": _sha256_file(object_manifest_path),
            },
            "objects": {
                key: value
                for key, value in object_verify.items()
                if key != "latestStates"
            },
            "referencedObjectCount": len(referenced),
            "references": referenced,
        }

    def _restore_minio(
        self,
        minio: Mapping[str, Any],
        bucket: str,
        backup: Path,
    ) -> dict[str, Any]:
        preflight = self._preflight_pg_restore(backup)
        manifest = _json_read(backup / "object-manifest.json")
        client = self._minio_create_bucket(minio, bucket)
        grouped: dict[str, list[dict[str, Any]]] = {}
        for item in manifest.get("objects", []):
            grouped.setdefault(str(item["key"]), []).append(item)
        restored: list[dict[str, Any]] = []
        for key in sorted(grouped):
            versions = sorted(
                grouped[key], key=lambda item: int(item["keyVersionOrder"])
            )
            for item in versions:
                if item.get("isDeleteMarker"):
                    client.remove_object(bucket, key)
                    restored.append(
                        {
                            "key": key,
                            "keyVersionOrder": int(item["keyVersionOrder"]),
                            "deleteMarker": True,
                        }
                    )
                else:
                    data = (backup / str(item["blob"])).read_bytes()
                    response = client.put_object(
                        bucket, key, io.BytesIO(data), len(data)
                    )
                    restored.append(
                        {
                            "key": key,
                            "keyVersionOrder": int(item["keyVersionOrder"]),
                            "versionId": response.version_id,
                            "bytes": len(data),
                            "sha256": _sha256_bytes(data),
                        }
                    )
                # Make target timestamps distinct so ordering never depends on version IDs.
                time.sleep(0.02)
        target_manifest = self._verify_restored_minio(
            client,
            bucket,
            manifest,
            restored,
        )
        _json_write(self.root / "recovery-object-manifest.json", target_manifest)
        return {
            "preflight": preflight,
            "bucket": bucket,
            "restoredVersionCount": len(restored),
            "versioning": target_manifest["versioning"],
            "latestVersionChecks": target_manifest["latestVersionChecks"],
            "deleteMarkerChecks": target_manifest["deleteMarkerChecks"],
            "orderedVersionChecks": target_manifest["orderedVersionChecks"],
        }

    def _verify_restored_minio(
        self,
        client: Minio,
        bucket: str,
        source_manifest: Mapping[str, Any],
        restored: list[dict[str, Any]],
    ) -> dict[str, Any]:
        target_items = list(client._list_objects(bucket, include_version=True))
        target_grouped: dict[str, list[dict[str, Any]]] = {}
        for sequence, item in enumerate(target_items):
            key = _safe_relative(str(item.object_name))
            entry: dict[str, Any] = {
                "key": key,
                "versionId": item.version_id or "null",
                "listSequence": sequence,
                "isLatest": self._is_latest(getattr(item, "is_latest", None)),
                "isDeleteMarker": bool(getattr(item, "is_delete_marker", False)),
                "lastModified": item.last_modified.isoformat() if item.last_modified else None,
                "bytes": int(item.size or 0),
            }
            if entry["isDeleteMarker"]:
                entry["content"] = "DELETE"
            else:
                response = client.get_object(
                    bucket, key, version_id=str(item.version_id)
                )
                try:
                    payload = response.read()
                finally:
                    response.close()
                    response.release_conn()
                entry["content"] = _sha256_bytes(payload)
                entry["bytes"] = len(payload)
            target_grouped.setdefault(key, []).append(entry)

        source_grouped: dict[str, list[dict[str, Any]]] = {}
        for item in source_manifest.get("objects", []):
            source_grouped.setdefault(str(item["key"]), []).append(item)

        ordered_checks: list[dict[str, Any]] = []
        latest_checks: list[dict[str, Any]] = []
        delete_marker_checks: list[dict[str, Any]] = []
        for key in sorted(source_grouped):
            source_versions = sorted(
                source_grouped[key], key=lambda item: int(item["keyVersionOrder"])
            )
            target_versions = target_grouped.get(key, [])
            timestamps = [str(item.get("lastModified")) for item in target_versions]
            if len(set(timestamps)) != len(timestamps):
                raise DrillError(f"恢复对象版本时间并列，拒绝使用 versionId 猜测顺序：{key}")
            target_versions.sort(key=lambda item: str(item.get("lastModified") or ""))
            source_sequence = [
                "DELETE" if item.get("isDeleteMarker") else str(item.get("sha256"))
                for item in source_versions
            ]
            target_sequence = [str(item["content"]) for item in target_versions]
            if source_sequence != target_sequence:
                raise DrillError(f"恢复对象按时间顺序的内容不一致：{key}")
            source_latest = next(item for item in source_versions if item["isLatest"])
            target_latest = next(
                (item for item in target_versions if item["isLatest"]), None
            )
            if target_latest is None:
                raise DrillError(f"恢复对象缺少最新版本标记：{key}")
            expected_latest = (
                "DELETE"
                if source_latest.get("isDeleteMarker")
                else str(source_latest.get("sha256"))
            )
            if str(target_latest["content"]) != expected_latest:
                raise DrillError(f"恢复对象最新版本内容不一致：{key}")
            if bool(target_latest["isDeleteMarker"]) != bool(
                source_latest.get("isDeleteMarker")
            ):
                raise DrillError(f"恢复对象最新删除标记状态不一致：{key}")
            if bool(source_latest.get("isDeleteMarker")):
                from minio.error import S3Error

                try:
                    client.stat_object(bucket, key)
                except S3Error:
                    pass
                else:
                    raise DrillError(f"最新 delete marker 后当前对象仍可读：{key}")
            else:
                current = client.get_object(bucket, key)
                try:
                    current_payload = current.read()
                finally:
                    current.close()
                    current.release_conn()
                if _sha256_bytes(current_payload) != source_latest.get("sha256"):
                    raise DrillError(f"恢复对象当前版本摘要不一致：{key}")
            ordered_checks.append(
                {
                    "key": key,
                    "versionCount": len(target_versions),
                    "orderedContents": target_sequence,
                }
            )
            latest_checks.append(
                {
                    "key": key,
                    "deleteMarker": bool(target_latest["isDeleteMarker"]),
                    "content": target_latest["content"],
                }
            )
            delete_marker_checks.append(
                {
                    "key": key,
                    "count": sum(bool(item["isDeleteMarker"]) for item in target_versions),
                    "expected": sum(
                        bool(item.get("isDeleteMarker")) for item in source_versions
                    ),
                }
            )
        if len(target_grouped) != len(source_grouped):
            raise DrillError("恢复对象 key 数量不一致")
        for check in delete_marker_checks:
            if check["count"] != check["expected"]:
                raise DrillError(f"恢复 delete marker 数量不一致：{check['key']}")
        return {
            "format": "fus-minio-version-snapshot-v1",
            "restoredAt": _utc_now(),
            "bucket": bucket,
            "versioning": client.get_bucket_versioning(bucket).status,
            "objects": restored,
            "latestVersionChecks": latest_checks,
            "deleteMarkerChecks": delete_marker_checks,
            "orderedVersionChecks": ordered_checks,
        }

    def _restore_pg_dump(
        self,
        pg: Mapping[str, Any],
        backup: Path,
        *,
        database: Optional[str] = None,
    ) -> dict[str, Any]:
        preflight = self._preflight_pg_restore(backup)
        dump_path = Path(preflight["dump"]["path"])
        target_database = database or str(pg["database"])
        empty = self._psql(
            pg,
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema NOT IN ('pg_catalog','information_schema');",
            database=target_database,
        )
        if int(empty) != 0:
            raise BackupIntegrityError("目标 PostgreSQL 非空；拒绝覆盖")
        listing = self._docker(
            "exec",
            "-i",
            str(pg["container"]),
            "pg_restore",
            "--list",
            input_bytes=dump_path.read_bytes(),
            log_name="recovery-pg_restore-list.txt",
            timeout=120,
        )
        toc_lines = [
            line for line in listing.output.splitlines() if line and not line.startswith(";")
        ]
        restored = self._docker(
            "exec",
            "-i",
            "-e",
            "PGPASSWORD",
            str(pg["container"]),
            "pg_restore",
            "-U",
            str(pg["user"]),
            "-d",
            target_database,
            "--no-owner",
            "--no-acl",
            "--exit-on-error",
            input_bytes=dump_path.read_bytes(),
            env={"PGPASSWORD": str(pg["password"])},
            log_name="recovery-pg_restore.txt",
            timeout=180,
        )
        if restored.returncode != 0:
            raise DrillError(f"pg_restore 失败：{restored.output[-2000:]}")
        return {
            "preflight": preflight,
            "targetDatabase": target_database,
            "tocEntries": len(toc_lines),
            "emptyBeforeRestore": True,
        }

    def _stop_containers_and_processes(self) -> None:
        for process in reversed(self.processes):
            try:
                self._stop_process(process)
            except Exception:
                pass
        for name in reversed(self.containers):
            self._docker("rm", "-f", name, check=False, timeout=45)

    def _sanitize_logs(self) -> None:
        for path in (self.root / "logs").glob("*"):
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            clean = _redact(text, self.secrets_to_hide)
            if clean != text:
                path.write_text(clean, encoding="utf-8")

    def _timestamp(self, name: str) -> None:
        self.timestamps[name] = _utc_now()
        self._log("timestamp", name=name)

    def _wait_export_job(
        self,
        client: httpx.Client,
        token: str,
        job_id: str,
        *,
        timeout: float = 90.0,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            response = client.get(f"/export-jobs/{job_id}", headers=self._auth(token))
            if response.status_code != 200:
                raise DrillError(f"读取恢复后导出任务失败：HTTP {response.status_code}")
            last = response.json()
            if last.get("status") in _TERMINAL_EXPORT:
                return last
            time.sleep(0.25)
        raise DrillError(f"恢复后导出任务未完成：{last.get('status')}")

    def run(self) -> dict[str, Any]:
        os.environ.setdefault("FUS_PSYCOPG_PATH", "/tmp/fus-psycopg.wTSESl")
        self._log("drill began", repo=str(self.repo), python=str(self.python))
        try:
            git_commit = self._run(
                ["git", "-C", str(self.repo), "rev-parse", "HEAD"],
                check=False,
            ).output.strip()
            docker_version = self._docker(
                "version", "--format", "{{.Server.Version}}", check=False
            ).output.strip()
            self.report["environment"] = {
                "gitCommit": git_commit,
                "appSourceDirty": bool(
                    self._run(
                        [
                            "git",
                            "-C",
                            str(self.repo),
                            "status",
                            "--porcelain",
                            "--",
                            "backend/app",
                            "backend/pyproject.toml",
                        ],
                        check=False,
                    ).output.strip()
                ),
                "appSourceTreeSha256": _sha256_tree(self.backend / "app"),
                "toolSourceSha256": _sha256_file(Path(__file__).resolve()),
                "python": self._run([str(self.python), "--version"]).output.strip(),
                "dockerServer": docker_version,
                "postgresImage": "postgres:16-alpine",
                "postgresImageId": self._docker(
                    "inspect", "--format", "{{.Id}}", "postgres:16-alpine"
                ).output.strip(),
                "minioBinary": str(self.minio_binary),
                "minioBinarySha256": _sha256_file(self.minio_binary),
                "minioVersion": self._run(
                    [str(self.minio_binary), "--version"], check=False
                ).output.strip(),
                "binding": "仅 127.0.0.1 动态端口",
                "envFilesCopied": False,
                "isolation": "同机 /var/tmp 独立源码副本、独立容器/进程、独立数据目录",
            }
            pg_result = self._run_postgres_minio()
            sqlite_result = self._run_sqlite_cli()
            self.report["postgresqlMinio"] = pg_result
            self.report["sqliteLocalDisk"] = sqlite_result
            self.report["status"] = "succeeded"
            self.report["finishedAt"] = _utc_now()
            self.report["durationSeconds"] = round(time.monotonic() - self.t0, 3)
            self.report["timestamps"] = self.timestamps
            self.report["limitations"] = [
                "使用合成小型数据与同机独立副本，不代表跨机故障域、生产容量、长事务或真实网络分区性能。",
                "源应用先优雅停止再导出，属于计划内一致性冻结；未演练断电导致的部分写入或磁盘损坏。",
                "MinIO 由官方 Go module 构建的可执行文件启动；本次环境关闭 sumdb 仅是限制记录，不是推荐配置，生产应使用经签名的制品。",
                "代为恢复的 PostgreSQL 目标为空库，工具拒绝非空目标；未在原库就地覆盖。",
                "历史认证会话是否可继续取决于是否恢复同一 AUTH_SECRET_KEY；本次使用同一合成密钥验证了兼容路径。",
            ]
            self.report["rollback"] = {
                "sourceData": "源 PG/MinIO 数据目录在 failure 阶段改为不可用路径，未删除，可人工回退。",
                "backup": "manifest、pg_dump、内容寻址对象 blob 与 SHA256 清单保持只读证据副本。",
                "recovery": "恢复实例使用新的容器名、端口和 bucket；失败时仅清理本 runId 标签资源。",
                "rule": "切换前保留原库/原 bucket；回退前必须再次冻结恢复环境，备份切换后新增数据库写入和新对象，再切回旧环境，禁止用旧备份覆盖现网。",
            }
            return self.report
        except Exception as exc:
            self.report["status"] = "failed"
            self.report["finishedAt"] = _utc_now()
            self.report["error"] = _redact(f"{type(exc).__name__}: {exc}", self.secrets_to_hide)
            self.report["traceback"] = _redact(traceback.format_exc(), self.secrets_to_hide)
            self._log("drill failed", error=type(exc).__name__)
            raise
        finally:
            if not self.keep_resources:
                self._stop_containers_and_processes()
            self._sanitize_logs()
            self.report["timestamps"] = self.timestamps
            _json_write(self.root / "drill-report.json", self.report)
            sums = []
            for path in sorted(self.root.rglob("*")):
                if path.is_file() and path.name not in {"SHA256SUMS", "drill-report.json"}:
                    sums.append(f"{_sha256_file(path)}  {path.relative_to(self.root).as_posix()}")
            (self.root / "SHA256SUMS").write_text("\n".join(sums) + "\n", encoding="utf-8")

    def _run_postgres_minio(self) -> dict[str, Any]:
        self._current_section = "postgresql-minio"
        section: dict[str, Any] = {
            "rpoDefinition": "允许丢失的业务写入数量/时间；本演练以冻结后停写、无新写入为准。",
            "rtoDefinition": "从确认源不可用到新应用健康可服务，以及到完成登录/引用/附件/导出验证的墙钟时间。",
        }
        source_app_dir = self._copy_backend("pg-source-app")
        recovery_app_dir = self._copy_backend("pg-recovery-app")
        source_pg = self._start_postgres("src", self.root / "source-pgdata")
        source_minio = self._start_minio("src")
        source_bucket = f"fus-source-{self.run_id}"
        source_client = self._minio_create_bucket(source_minio, source_bucket)
        auth_secret = secrets.token_urlsafe(48)
        self.secrets_to_hide.add(auth_secret)
        database_url = (
            f"postgresql+psycopg://{source_pg['user']}:{source_pg['password']}"
            f"@{source_pg['endpoint'] if 'endpoint' in source_pg else '127.0.0.1:' + str(source_pg['port'])}"
            f"/{source_pg['database']}"
        )
        scene = self._seed(source_app_dir, database_url, label="source")
        source_work = self.root / "source-work"
        source_env = self._app_env(
            database_url=database_url,
            storage_backend="minio",
            work_dir=source_work,
            auth_secret=auth_secret,
            minio=source_minio,
            bucket=source_bucket,
            inline_export=False,
        )
        source_app = self._start_app(source_app_dir, source_env, log_name="source-app.log")
        self._timestamp("sourceAppReady")
        source_files = {
            f"alpha-{self.run_id}.pdf": (b"drill-alpha\n" * 8193),
            f"beta-{self.run_id}.pdf": (b"drill-beta\n" * 4097),
        }
        expected_files = {name: (_sha256_bytes(data), len(data)) for name, data in source_files.items()}
        with self._api_client(source_app) as client:
            teacher_login, teacher_token = self._login(client, scene, role="teacher")
            student_login, student_token = self._login(client, scene, role="student")
            submission = self._submit(
                client,
                scene,
                student_token,
                list(source_files.items()),
                comment="灾备演练多附件",
            )
            source_downloads = self._download_and_verify(
                client, student_token, submission, expected_files
            )
            export_job_response = client.post(
                "/export-jobs",
                headers=self._auth(teacher_token),
                json={
                    "scopeType": "assignment",
                    "scopeId": scene["assignmentId"],
                    "exportType": "archive",
                },
            )
            if export_job_response.status_code != 200:
                raise DrillError(f"创建排队导出任务失败：{export_job_response.text[:1000]}")
            export_job = export_job_response.json()
            if export_job.get("status") != "queued":
                raise DrillError("源导出任务未被冻结为 queued")
            resumable_size = 4096
            resumable_data = b"temporary-resumable-state" * (resumable_size // 26 + 1)
            resumable_data = resumable_data[:resumable_size]
            resumable = client.post(
                "/submissions/resumable",
                headers=self._auth(student_token),
                json={
                    "assignmentId": scene["assignmentId"],
                    "operationId": f"resume-{self.run_id}",
                    "files": [
                        {
                            "clientId": "file-1",
                            "name": f"temp-{self.run_id}.pdf",
                            "size": len(resumable_data),
                            "lastModified": 0,
                            "type": "application/pdf",
                            "sha256": _sha256_bytes(resumable_data),
                        }
                    ],
                },
            )
            if resumable.status_code != 200:
                raise DrillError(f"创建断点上传临时会话失败：{resumable.text[:1000]}")
            resumable_id = str(resumable.json()["uploadId"])
        source_snapshot = self._snapshot_database_json(source_pg)
        section["source"] = {
            "postgres": {"version": self._psql(source_pg, "SHOW server_version;"), "imageId": source_pg["imageId"]},
            "bucketVersioning": source_client.get_bucket_versioning(source_bucket).status,
            "teacherLogin": teacher_login["user"]["role"],
            "studentLogin": student_login["user"]["role"],
            "submissionId": submission["id"],
            "attachments": source_downloads,
            "queuedExportJobId": export_job["id"],
            "resumableTemporarySessionCreated": bool(resumable_id),
            "databaseSnapshot": source_snapshot,
        }
        # Freeze: stop the only writer, prove HTTP writes fail, then dump/snapshot.
        self._timestamp("freezeStarted")
        self._stop_process(source_app["process"])
        self._timestamp("freezeCompleted")
        try:
            httpx.post(
                f"{source_app['baseUrl']}/auth/login/teacher",
                json={"account": scene["teacherAccount"], "password": scene["teacherPassword"]},
                timeout=1.5,
                trust_env=False,
            )
            post_freeze_blocked = False
        except Exception:
            post_freeze_blocked = True
        if not post_freeze_blocked:
            raise DrillError("停写后源应用仍可接受请求")
        pre_dump_lsn = self._psql(source_pg, "SELECT pg_current_wal_lsn()::text;")
        backup = self.root / "pg-backup"
        backup.mkdir(mode=0o700)
        dump = backup / "database.dump"
        dump_meta = self._pg_dump(source_pg, dump)
        object_manifest = self._snapshot_minio(source_minio, source_bucket, backup)
        object_verify = self._verify_object_backup(backup)
        database_snapshot_path = backup / "database-snapshot.json"
        _json_write(database_snapshot_path, source_snapshot)
        referenced_ids = {
            str(item.get("storageId"))
            for sub in source_snapshot.get("submissions", [])
            for item in sub.get("files", [])
            if item.get("storageId")
        }
        latest_hashes = {
            item["key"]: item.get("sha256")
            for item in object_manifest["objects"]
            if item.get("isLatest") and not item.get("isDeleteMarker")
        }
        missing_refs = sorted(referenced_ids - set(latest_hashes))
        if missing_refs:
            raise DrillError(f"备份对象缺少数据库引用：{len(missing_refs)} 个")
        manifest = {
            "format": "fus-postgres-minio-half-point-backup-v1",
            "createdAt": _utc_now(),
            "freezeStartedAt": self.timestamps["freezeStarted"],
            "freezeCompletedAt": self.timestamps["freezeCompleted"],
            "database": {
                **dump_meta,
                "path": "database.dump",
                "snapshotPath": "database-snapshot.json",
                "snapshotBytes": database_snapshot_path.stat().st_size,
                "snapshotSha256": _sha256_file(database_snapshot_path),
                "preDumpWalLsn": pre_dump_lsn,
                "postDumpWalLsn": self._psql(source_pg, "SELECT pg_current_wal_lsn()::text;"),
                "txidSnapshot": self._psql(source_pg, "SELECT txid_current_snapshot()::text;"),
            },
            "objects": {
                "manifestPath": "object-manifest.json",
                "manifestBytes": (backup / "object-manifest.json").stat().st_size,
                "manifestSha256": _sha256_file(backup / "object-manifest.json"),
                **object_verify,
                "bucket": source_bucket,
                "versioning": "Enabled",
                "referencedStorageIdCount": len(referenced_ids),
            },
            "source": {
                "postgresImage": "postgres:16-alpine",
                "postgresImageId": source_pg["imageId"],
                "postgresVersion": section["source"]["postgres"]["version"],
                "minioVersion": self._run([str(self.minio_binary), "--version"], check=False).output.strip(),
            },
        }
        _json_write(backup / "manifest.json", manifest)
        section["freeze"] = {
            "postFreezeWritesAccepted": False,
            "databaseWalUnchangedAcrossDump": manifest["database"]["preDumpWalLsn"] == manifest["database"]["postDumpWalLsn"],
            "dump": dump_meta,
            "objects": object_verify,
            "referencedStorageIds": len(referenced_ids),
            "missingReferencedObjects": 0,
        }
        # Prepare self-created corrupt/missing copies. They are passed through the
        # real restore entry points after the isolated recovery services start.
        tampered = self.root / "negative-object-tampered"
        shutil.copytree(backup, tampered)
        first_blob = next((tampered / "objects" / "blobs").iterdir())
        first_blob.write_bytes(first_blob.read_bytes() + b"tampered")
        missing_copy = self.root / "negative-object-missing"
        shutil.copytree(backup, missing_copy)
        next((missing_copy / "objects" / "blobs").iterdir()).unlink()
        damaged_dump = self.root / "negative-database-dump"
        shutil.copytree(backup, damaged_dump)
        (damaged_dump / "database.dump").write_bytes(
            (damaged_dump / "database.dump").read_bytes() + b"x"
        )
        # Simulate source unavailability without deleting rollback data.
        app_stopped = source_app["process"].poll() is not None
        source_app_port_closed = not _port_open(source_app["port"])
        self._stop_process(source_minio["process"])
        minio_stopped = source_minio["process"].poll() is not None
        source_minio_port_closed = not _port_open(source_minio["port"])
        self._docker("rm", "-f", source_pg["container"], check=False, timeout=45)
        if source_pg["container"] in self.containers:
            self.containers.remove(source_pg["container"])
        pg_inspect = self._docker(
            "inspect", str(source_pg["container"]), check=False, timeout=30
        )
        source_pg_container_absent = pg_inspect.returncode != 0
        source_pg_port_closed = not _port_open(source_pg["port"])
        if not all(
            [
                app_stopped,
                source_app_port_closed,
                minio_stopped,
                source_minio_port_closed,
                source_pg_container_absent,
                source_pg_port_closed,
            ]
        ):
            raise DrillError("源服务停止确认失败")
        self._timestamp("incidentConfirmed")
        source_q = Path(source_pg["dataDir"])
        source_m = Path(source_minio["dataDir"])
        if source_q.exists():
            source_q.rename(self.root / "source-pgdata.quarantined")
        if source_m.exists():
            source_m.rename(self.root / "source-minio-data.quarantined")
        shutil.rmtree(source_app_dir)
        section["sourceFailure"] = {
            "appStopped": app_stopped,
            "appPortClosed": source_app_port_closed,
            "postgresStopped": source_pg_container_absent,
            "postgresPortClosed": source_pg_port_closed,
            "minioStopped": minio_stopped,
            "minioPortClosed": source_minio_port_closed,
            "sourceDirectoriesQuarantined": True,
            "sourceApplicationCopyRemoved": True,
        }
        self._timestamp("recoveryStarted")
        recovery_pg = self._start_postgres("dst", self.root / "recovery-pgdata")
        recovery_minio = self._start_minio("dst")
        recovery_url = (
            f"postgresql+psycopg://{recovery_pg['user']}:{recovery_pg['password']}"
            f"@127.0.0.1:{recovery_pg['port']}/{recovery_pg['database']}"
        )
        recovery_target_bucket = f"fus-recovery-{self.run_id}"
        guard_client = self._minio_client(recovery_minio)

        # Corrupt dump: call the real restore entry on a new empty guard database.
        damaged_guard_db = f"negdump_{self.run_id.replace('-', '_')}"
        self._psql(recovery_pg, f'CREATE DATABASE "{damaged_guard_db}";')
        dump_corrupt_rejected = False
        try:
            self._restore_pg_dump(
                recovery_pg, damaged_dump, database=damaged_guard_db
            )
        except BackupIntegrityError:
            dump_corrupt_rejected = True
        damaged_guard_tables = int(
            self._psql(
                recovery_pg,
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema NOT IN ('pg_catalog','information_schema');",
                database=damaged_guard_db,
            )
        )
        self._psql(recovery_pg, f'DROP DATABASE "{damaged_guard_db}";')
        if not dump_corrupt_rejected or damaged_guard_tables != 0:
            raise DrillError("损坏 pg_dump 未在真实恢复入口前阻止写入")

        # Corrupt/missing object copies: call the real object restore entry and
        # assert it refuses before creating the target bucket.
        corrupt_bucket = f"fus-negative-corrupt-{self.run_id}"
        missing_bucket = f"fus-negative-missing-{self.run_id}"
        corrupt_rejected = False
        try:
            self._restore_minio(recovery_minio, corrupt_bucket, tampered)
        except BackupIntegrityError:
            corrupt_rejected = True
        missing_rejected = False
        try:
            self._restore_minio(recovery_minio, missing_bucket, missing_copy)
        except BackupIntegrityError:
            missing_rejected = True
        if not corrupt_rejected or not missing_rejected:
            raise DrillError("损坏/缺件对象备份未在真实恢复入口被拒绝")
        if guard_client.bucket_exists(corrupt_bucket) or guard_client.bucket_exists(
            missing_bucket
        ):
            raise DrillError("负向对象恢复在预检失败后仍创建了 bucket")

        # Existing non-empty PG target: invoke the real restore entry and verify
        # both an explicit rejection and unchanged sentinel content.
        guard_db = f"guard_{self.run_id.replace('-', '_')}"
        self._psql(recovery_pg, f'CREATE DATABASE "{guard_db}";')
        self._psql(
            recovery_pg,
            "CREATE TABLE sentinel(value text); INSERT INTO sentinel VALUES ('keep');",
            database=guard_db,
        )
        pg_guard_rejected = False
        try:
            self._restore_pg_dump(recovery_pg, backup, database=guard_db)
        except BackupIntegrityError:
            pg_guard_rejected = True
        sentinel_value = self._psql(
            recovery_pg, "SELECT value FROM sentinel;", database=guard_db
        )
        guard_table_count = int(
            self._psql(
                recovery_pg,
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema NOT IN ('pg_catalog','information_schema');",
                database=guard_db,
            )
        )
        self._psql(recovery_pg, f'DROP DATABASE "{guard_db}";')
        if not pg_guard_rejected or sentinel_value != "keep" or guard_table_count != 1:
            raise DrillError("非空 PostgreSQL 目标未在真实恢复入口被拒绝")

        # Existing bucket target: invoke the real object restore entry and verify
        # the pre-existing sentinel object is unchanged.
        guard_client.make_bucket(recovery_target_bucket)
        guard_client.put_object(
            recovery_target_bucket,
            "guard.txt",
            io.BytesIO(b"keep"),
            4,
        )
        bucket_guard_rejected = False
        try:
            self._restore_minio(recovery_minio, recovery_target_bucket, backup)
        except BackupIntegrityError:
            bucket_guard_rejected = True
        guard_read = guard_client.get_object(
            recovery_target_bucket, "guard.txt"
        )
        try:
            bucket_guard_data = guard_read.read()
        finally:
            guard_read.close()
            guard_read.release_conn()
        if not bucket_guard_rejected or bucket_guard_data != b"keep":
            raise DrillError("已存在 bucket 未在真实恢复入口被拒绝或内容被改写")
        guard_client.remove_object(recovery_target_bucket, "guard.txt")
        guard_client.remove_bucket(recovery_target_bucket)
        section["negativeChecks"] = {
            "corruptObjectBlobRejectedByRestoreEntry": corrupt_rejected,
            "missingObjectBlobRejectedByRestoreEntry": missing_rejected,
            "corruptPostgresDumpRejectedByRestoreEntry": dump_corrupt_rejected,
            "negativeTargetsNotCreated": True,
        }
        section["targetProtection"] = {
            "nonEmptyPostgresRestoreEntryRejected": pg_guard_rejected,
            "sentinelUnchanged": sentinel_value == "keep",
            "guardTableCount": guard_table_count,
            "existingBucketRestoreEntryRejected": bucket_guard_rejected,
            "bucketSentinelUnchanged": bucket_guard_data == b"keep",
        }

        pg_restore_result = self._restore_pg_dump(recovery_pg, backup)
        self._timestamp("postgresRestored")
        object_restore = self._restore_minio(
            recovery_minio, recovery_target_bucket, backup
        )
        self._timestamp("objectsRestored")
        recovered_snapshot = self._snapshot_database_json(recovery_pg)
        if recovered_snapshot.get("counts") != source_snapshot.get("counts"):
            raise DrillError("恢复后 PostgreSQL 表计数与备份点不一致")
        if recovered_snapshot.get("submissions") != source_snapshot.get("submissions"):
            raise DrillError("恢复后提交引用与备份点不一致")
        recovery_work = self.root / "recovery-work"
        recovery_env = self._app_env(
            database_url=recovery_url,
            storage_backend="minio",
            work_dir=recovery_work,
            auth_secret=auth_secret,
            minio=recovery_minio,
            bucket=recovery_target_bucket,
            inline_export=True,
        )
        recovered_app = self._start_app(
            recovery_app_dir, recovery_env, log_name="recovered-app-first.log"
        )
        self._timestamp("recoveredAppReady")
        with self._api_client(recovered_app) as client:
            _, fresh_teacher = self._login(client, scene, role="teacher")
            _, fresh_student = self._login(client, scene, role="student")
            historical_session = client.get("/me", headers=self._auth(teacher_token))
            if historical_session.status_code != 200:
                raise DrillError("已恢复的历史服务端会话未按预期可用")
            stale = client.get(
                f"/submissions/resumable/{resumable_id}",
                headers=self._auth(student_token),
            )
            if stale.status_code != 404:
                raise DrillError("源临时断点会话不应在新隔离目录中被误认领")
            jobs_list = client.get("/export-jobs", headers=self._auth(fresh_teacher))
            if jobs_list.status_code != 200:
                raise DrillError("恢复后无法读取排队导出任务")
            resumed_job = self._wait_export_job(client, fresh_teacher, str(export_job["id"]))
            resumed_missing = resumed_job.get("result", {}).get("missing", [])
            if (
                resumed_job.get("status") != "succeeded"
                or int(resumed_job.get("missingCount") or 0) != 0
                or resumed_missing not in ([], None)
            ):
                raise DrillError(
                    "恢复后排队导出任务未达到无缺件 succeeded："
                    f"status={resumed_job.get('status')} "
                    f"missingCount={resumed_job.get('missingCount')}"
                )
        # Restart recovered app before final user acceptance checks.
        self._stop_process(recovered_app["process"])
        self._timestamp("recoveredAppRestartStarted")
        recovered_app = self._start_app(
            recovery_app_dir, recovery_env, log_name="recovered-app-second.log"
        )
        self._timestamp("recoveredAppRestarted")
        with self._api_client(recovered_app) as client:
            teacher_after, teacher_after_token = self._login(client, scene, role="teacher")
            student_after, student_after_token = self._login(client, scene, role="student")
            submissions_response = client.get(
                "/submissions", headers=self._auth(student_after_token)
            )
            if submissions_response.status_code != 200:
                raise DrillError("恢复重启后提交列表读取失败")
            submissions = submissions_response.json()
            if len(submissions) != 1 or submissions[0]["id"] != submission["id"]:
                raise DrillError("恢复重启后提交记录/ID 不一致")
            recovered_downloads = self._download_and_verify(
                client, student_after_token, submissions[0], expected_files
            )
            pre_new_export = self._verify_export_zip(
                client,
                teacher_after_token,
                scene["assignmentId"],
                {name: digest for name, (digest, _size) in expected_files.items()},
            )
            new_name = f"post-recovery-{self.run_id}.pdf"
            new_payload = b"post-recovery-new-submission\n" * 3001
            new_submission = self._submit(
                client,
                scene,
                student_after_token,
                [(new_name, new_payload)],
                comment="恢复后新提交",
            )
            new_download = client.get(
                f"/submissions/{new_submission['id']}/file",
                params={"storageId": new_submission["files"][0]["storageId"]},
                headers=self._auth(student_after_token),
            )
            if new_download.status_code != 200 or _sha256_bytes(new_download.content) != _sha256_bytes(new_payload):
                raise DrillError("恢复后新提交下载摘要不一致")
            post_export = self._verify_export_zip(
                client,
                teacher_after_token,
                scene["assignmentId"],
                {new_name: _sha256_bytes(new_payload)},
            )
        final_counts = self._table_counts(recovery_pg)
        if final_counts["submissions"] != 1:
            raise DrillError("恢复后新提交未保持单学生单作业唯一行")
        self._timestamp("validationCompleted")
        rto_health = (
            datetime.fromisoformat(self.timestamps["recoveredAppReady"])
            - datetime.fromisoformat(self.timestamps["incidentConfirmed"])
        ).total_seconds()
        rto_validated = (
            datetime.fromisoformat(self.timestamps["validationCompleted"])
            - datetime.fromisoformat(self.timestamps["incidentConfirmed"])
        ).total_seconds()
        return {
            "status": "succeeded",
            "source": section["source"],
            "sourceFailure": section["sourceFailure"],
            "freeze": section["freeze"],
            "negativeChecks": section["negativeChecks"],
            "targetProtection": section["targetProtection"],
            "restore": {
                "postgresVersion": self._psql(recovery_pg, "SHOW server_version;"),
                "postgresImageId": recovery_pg["imageId"],
                "preflightAndRestore": pg_restore_result,
                "objectRestore": object_restore,
                "tableCountsBefore": source_snapshot["counts"],
                "tableCountsAfterRestore": recovered_snapshot["counts"],
                "submissionReferencesEqual": True,
                "foreignKeyRows": int(
                    self._psql(
                        recovery_pg,
                        "SELECT count(*) FROM submissions s "
                        "LEFT JOIN users u ON u.id=s.student_id "
                        "LEFT JOIN assignments a ON a.id=s.assignment_id "
                        "WHERE u.id IS NULL OR a.id IS NULL;",
                    )
                ),
            },
            "postRecovery": {
                "historicalSessionAccepted": True,
                "freshTeacherLogin": teacher_after["user"]["role"],
                "freshStudentLogin": student_after["user"]["role"],
                "staleResumableSessionStatus": stale.status_code,
                "resumedExportJob": {
                    "id": resumed_job["id"],
                    "status": resumed_job["status"],
                    "missingCount": int(resumed_job.get("missingCount") or 0),
                    "filesDone": resumed_job.get("filesDone"),
                    "filesTotal": resumed_job.get("filesTotal"),
                    "downloadable": resumed_job.get("downloadable"),
                },
                "originalAttachmentDownloads": recovered_downloads,
                "preNewSubmissionExport": pre_new_export,
                "newSubmission": {
                    "id": new_submission["id"],
                    "name": new_name,
                    "bytes": len(new_payload),
                    "sha256": _sha256_bytes(new_payload),
                    "downloadStatus": 200,
                },
                "postNewSubmissionExport": post_export,
                "finalTableCounts": final_counts,
            },
            "rpo": {
                "observedWritesLost": 0,
                "acceptedWritesAfterFreeze": 0,
                "walUnchangedAcrossDump": section["freeze"]["databaseWalUnchangedAcrossDump"],
                "measuredBackupLagSeconds": round(
                    (
                        datetime.fromisoformat(manifest["createdAt"])
                        - datetime.fromisoformat(self.timestamps["freezeCompleted"])
                    ).total_seconds(),
                    3,
                ),
            },
            "rto": {
                "healthReadySeconds": round(rto_health, 3),
                "fullValidationSeconds": round(rto_validated, 3),
                "restoreOnlySeconds": round(
                    (
                        datetime.fromisoformat(self.timestamps["objectsRestored"])
                        - datetime.fromisoformat(self.timestamps["recoveryStarted"])
                    ).total_seconds(),
                    3,
                ),
            },
            "evidence": {
                "backup": str(backup),
                "manifest": str(backup / "manifest.json"),
                "objectManifest": str(backup / "object-manifest.json"),
                "databaseSnapshot": str(database_snapshot_path),
                "recoveryObjectManifest": str(self.root / "recovery-object-manifest.json"),
            },
        }

    def _run_sqlite_cli(self) -> dict[str, Any]:
        self._current_section = "sqlite-localdisk"
        app_dir = self._copy_backend("sqlite-app")
        scenario = self.root / "sqlite"
        source_root = scenario / "source"
        source_root.mkdir(parents=True, mode=0o700)
        database = source_root / "business.db"
        storage_dir = source_root / "storage"
        database_url = f"sqlite+pysqlite:///{database}"
        scene = self._seed(app_dir, database_url, label="sqlite-source")
        files = {
            "sqlite-a.pdf": b"sqlite-localdisk-a\n" * 4096,
            "sqlite-b.pdf": b"sqlite-localdisk-b\n" * 2048,
        }
        seed_attachments = r'''
import hashlib, json, os
from datetime import datetime
from app.adapters.storage_service import LocalDiskStorageService
from app.db import create_db_engine, create_session_factory
from app.repository import Repository
engine = create_db_engine(os.environ["DRILL_DATABASE_URL"])
session = create_session_factory(engine)()
repo = Repository(session)

def save(name, payload):
    storage = LocalDiskStorageService(os.environ["DRILL_STORAGE_DIR"])
    result = storage.save(name, payload, prefix="灾备演练/课程/学生")
    assert result.ok and result.storage_id
    return {"name": name, "size": len(payload), "type": ".pdf", "storageId": result.storage_id, "sha256": hashlib.sha256(payload).hexdigest()}

try:
    items = [
        save("sqlite-a.pdf", b"sqlite-localdisk-a\n" * 4096),
        save("sqlite-b.pdf", b"sqlite-localdisk-b\n" * 2048),
    ]
    with repo.transaction():
        sub = repo.create_submission(
            student_id=os.environ["DRILL_STUDENT_DB_ID"],
            assignment_id=os.environ["DRILL_ASSIGNMENT_ID"],
            files=items, comment="SQLite CLI 灾备演练", submitted_at=datetime.now(),
        )
    print(json.dumps({"submissionId": sub.id, "files": items}, ensure_ascii=False))
finally:
    session.close(); engine.dispose()
'''
        env = {
            "PYTHONPATH": str(app_dir),
            "DRILL_DATABASE_URL": database_url,
            "DRILL_STORAGE_DIR": str(storage_dir),
            "DRILL_STUDENT_DB_ID": scene["studentDbId"],
            "DRILL_ASSIGNMENT_ID": scene["assignmentId"],
        }
        seeded = json.loads(
            self._run(
                [str(self.python), "-c", seed_attachments],
                cwd=app_dir,
                env=env,
                log_name="sqlite-attachment-seed.txt",
            ).output.strip().splitlines()[-1]
        )
        backup = scenario / "backup"
        cli_base = [str(self.python), "-m", "app.maintenance"]
        create = self._run(
            [
                *cli_base,
                "backup",
                "create",
                "--database",
                str(database),
                "--storage-backend",
                "local",
                "--storage-dir",
                str(storage_dir),
                "--output",
                str(backup),
                "--confirm-quiesced",
            ],
            cwd=app_dir,
            log_name="sqlite-cli-create.json",
        )
        if json.loads(create.output.strip().splitlines()[-1]).get("status") != "created":
            raise DrillError("SQLite backup CLI 未创建备份")
        verify = self._run(
            [*cli_base, "backup", "verify", "--backup", str(backup)],
            cwd=app_dir,
            log_name="sqlite-cli-verify.json",
        )
        verify_payload = json.loads(verify.output.strip().splitlines()[-1])
        if verify_payload.get("verified") is not True or verify_payload.get("attachmentCount") != 2:
            raise DrillError("SQLite backup CLI 只读校验失败")
        # Existing target protection.
        guarded_target = scenario / "guarded-target"
        guarded_target.mkdir()
        sentinel = guarded_target / "sentinel.txt"
        sentinel.write_text("keep", encoding="utf-8")
        existing_target = self._run(
            [
                *cli_base,
                "backup",
                "restore",
                "--backup",
                str(backup),
                "--target",
                str(guarded_target),
                "--confirm-isolated-restore",
            ],
            cwd=app_dir,
            check=False,
            log_name="sqlite-cli-existing-target.txt",
        )
        if existing_target.returncode == 0 or sentinel.read_text(encoding="utf-8") != "keep":
            raise DrillError("SQLite 已存在恢复目标未被保护")
        # Corrupt and missing copies must be rejected and cannot create targets.
        corrupt = scenario / "corrupt-backup"
        shutil.copytree(backup, corrupt)
        corrupt_attachment = next((corrupt / "attachments").rglob("*.*"))
        corrupt_attachment.write_bytes(corrupt_attachment.read_bytes() + b"tampered")
        corrupt_target = scenario / "corrupt-target"
        corrupt_run = self._run(
            [
                *cli_base,
                "backup",
                "restore",
                "--backup",
                str(corrupt),
                "--target",
                str(corrupt_target),
                "--confirm-isolated-restore",
            ],
            cwd=app_dir,
            check=False,
            log_name="sqlite-cli-corrupt.txt",
        )
        missing = scenario / "missing-backup"
        shutil.copytree(backup, missing)
        next((missing / "attachments").rglob("*.*")).unlink()
        missing_target = scenario / "missing-target"
        missing_run = self._run(
            [
                *cli_base,
                "backup",
                "restore",
                "--backup",
                str(missing),
                "--target",
                str(missing_target),
                "--confirm-isolated-restore",
            ],
            cwd=app_dir,
            check=False,
            log_name="sqlite-cli-missing.txt",
        )
        if corrupt_run.returncode == 0 or missing_run.returncode == 0:
            raise DrillError("SQLite 损坏/缺件备份未被拒绝")
        if corrupt_target.exists() or missing_target.exists():
            raise DrillError("SQLite 校验失败后目标不应存在")
        source_backup_db_hash = _sha256_file(backup / "database.sqlite3")
        storage_quarantine = source_root / "storage.quarantined"
        Path(storage_dir).rename(storage_quarantine)
        Path(database).rename(source_root / "business.db.quarantined")
        restored = scenario / "restored"
        restore_run = self._run(
            [
                *cli_base,
                "backup",
                "restore",
                "--backup",
                str(backup),
                "--target",
                str(restored),
                "--confirm-isolated-restore",
            ],
            cwd=app_dir,
            log_name="sqlite-cli-restore.json",
        )
        restore_payload = json.loads(restore_run.output.strip().splitlines()[-1])
        if restore_payload.get("status") != "restored":
            raise DrillError("SQLite CLI 隔离恢复失败")
        restored_manifest = _json_read(restored / "restore-manifest.json")
        restored_db_hash = _sha256_file(restored / "database.sqlite3")
        if restored_manifest.get("databaseSha256") != restored_db_hash:
            raise DrillError("SQLite 恢复数据库摘要与恢复清单不一致")
        if restored_manifest.get("attachmentCount") != 2:
            raise DrillError("SQLite 恢复附件数量不一致")
        restored_storage = restored / "storage"
        for item in seeded["files"]:
            path = restored_storage / item["storageId"]
            if not path.is_file() or _sha256_file(path) != item["sha256"]:
                raise DrillError("SQLite 恢复附件摘要不一致")
        auth_secret = secrets.token_urlsafe(48)
        self.secrets_to_hide.add(auth_secret)
        app_work = scenario / "restored-work"
        app_env = self._app_env(
            database_url=f"sqlite+pysqlite:///{restored / 'database.sqlite3'}",
            storage_backend="local",
            work_dir=app_work,
            auth_secret=auth_secret,
            inline_export=True,
        )
        app_env["STORAGE_DIR"] = str(restored_storage)
        app = self._start_app(app_dir, app_env, log_name="sqlite-restored-app.log")
        expected = {name: _sha256_bytes(data) for name, data in files.items()}
        with self._api_client(app) as client:
            _, teacher_token = self._login(client, scene, role="teacher")
            _, student_token = self._login(client, scene, role="student")
            response = client.get("/submissions", headers=self._auth(student_token))
            if response.status_code != 200 or len(response.json()) != 1:
                raise DrillError("SQLite 恢复后提交列表不一致")
            submission_payload = response.json()[0]
            downloads = self._download_and_verify(
                client,
                student_token,
                submission_payload,
                {name: (digest, len(files[name])) for name, digest in expected.items()},
            )
            pre_export = self._verify_export_zip(
                client, teacher_token, scene["assignmentId"], expected
            )
            new_name = "sqlite-post-recovery.pdf"
            new_payload = b"sqlite-post-recovery\n" * 2048
            new_submission = self._submit(
                client,
                scene,
                student_token,
                [(new_name, new_payload)],
                comment="SQLite 恢复后新提交",
            )
            post_export = self._verify_export_zip(
                client,
                teacher_token,
                scene["assignmentId"],
                {new_name: _sha256_bytes(new_payload)},
            )
        return {
            "status": "succeeded",
            "backupCreate": {
                "status": "created",
                "databaseSha256": source_backup_db_hash,
                "databaseBytes": (backup / "database.sqlite3").stat().st_size,
            },
            "backupVerify": verify_payload,
            "targetProtection": {
                "existingTargetRejected": True,
                "sentinelUnchanged": True,
            },
            "negativeChecks": {
                "corruptAttachmentRejected": True,
                "missingAttachmentRejected": True,
                "failedTargetsAbsent": True,
            },
            "sourceUnavailable": {
                "databaseQuarantined": True,
                "storageQuarantined": True,
            },
            "restore": {
                "status": "restored",
                "databaseSha256": restored_db_hash,
                "backupDatabaseSha256": source_backup_db_hash,
                "attachmentsVerifiedBeforeNewSubmission": 2,
                "storageFilesAfterNewSubmission": len(
                    [p for p in restored_storage.rglob("*") if p.is_file()]
                ),
            },
            "postRecovery": {
                "teacherLogin": "teacher",
                "studentLogin": "student",
                "attachmentDownloads": downloads,
                "preNewSubmissionExport": pre_export,
                "newSubmissionId": new_submission["id"],
                "postNewSubmissionExport": post_export,
            },
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="隔离 PostgreSQL+MinIO / SQLite+LocalDisk 灾备演练")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="执行完整演练")
    run.add_argument("--repo", default=str(Path(__file__).resolve().parents[2]))
    run.add_argument("--python", default=sys.executable)
    run.add_argument(
        "--minio-binary",
        default=os.getenv("MINIO_BINARY", "/var/tmp/fus-minio-bootstrap/minio"),
    )
    run.add_argument("--evidence-dir", default=None)
    run.add_argument("--keep-resources", action="store_true")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command != "run":
        raise SystemExit(2)
    root = _new_run_root(args.evidence_dir)
    drill = Drill(
        repo=Path(args.repo),
        python=Path(args.python),
        minio_binary=Path(args.minio_binary),
        keep_resources=args.keep_resources,
        root=root,
    )
    try:
        report = drill.run()
    except Exception as exc:
        print(json.dumps({"status": "failed", "evidenceDir": str(root), "error": _redact(str(exc), drill.secrets_to_hide)}, ensure_ascii=False))
        return 1
    print(json.dumps({"status": report["status"], "evidenceDir": str(root), "report": str(root / "drill-report.json")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
