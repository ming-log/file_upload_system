#!/usr/bin/env python3
"""Business-level driver for the isolated multi-instance Compose drill.

This script runs inside the drill Compose network.  It creates only synthetic
records, keeps passwords/tokens/codes in process memory, and writes a state file
containing opaque identifiers and checksums for later failover/recovery stages.
Evidence output is deliberately free of credentials and one-time download URLs.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import concurrent.futures
import email
import hashlib
import io
import json
import os
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from email.header import decode_header, make_header

from app.adapters.email_service import EmailService


FRONTEND_ORIGIN = "http://frontend"
FRONTEND_API = f"{FRONTEND_ORIGIN}/api"
CAPTURE_DIR = Path(os.getenv("DRILL_CAPTURE_DIR", "/capture"))
NOAUTH_CAPTURE_DIR = Path(os.getenv("DRILL_NOAUTH_CAPTURE_DIR", "/capture-noauth"))
STATE_FILE = Path(os.getenv("DRILL_STATE_FILE", "/state/state.json"))
EVIDENCE_FILE = Path(os.getenv("DRILL_EVIDENCE_FILE", "/state/evidence.json"))
SYNTHETIC_SCHOOL = "隔离演练大学"
SYNTHETIC_STUDENT_ID = "DRILL-S001"
SYNTHETIC_EMAIL = "student@drill.invalid"


class DrillError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ApiClient:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")

    def request(
        self,
        method: str,
        path: str,
        *,
        token: Optional[str] = None,
        json_body: Any = None,
        data: Optional[bytes] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: float = 120.0,
        expected: tuple[int, ...] = (200,),
    ) -> tuple[int, bytes, dict[str, str]]:
        request_headers = {"Connection": "close"}
        if token:
            request_headers["Authorization"] = f"Bearer {token}"
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        if headers:
            request_headers.update(headers)
        request = urllib.request.Request(
            f"{self.base}{path}",
            data=data,
            headers=request_headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status = int(response.status)
                body = response.read()
                response_headers = {key.lower(): value for key, value in response.headers.items()}
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            body = exc.read()
            response_headers = {key.lower(): value for key, value in exc.headers.items()}
        if status not in expected:
            safe_body = body[:800].decode("utf-8", "replace")
            raise DrillError(
                f"unexpected HTTP {status} for {method} {urllib.parse.urlsplit(path).path}: {safe_body}"
            )
        return status, body, response_headers

    def json(self, method: str, path: str, **kwargs: Any) -> Any:
        _, body, _ = self.request(method, path, **kwargs)
        return json.loads(body)

    def download(self, path: str, **kwargs: Any) -> tuple[bytes, dict[str, str]]:
        _, body, headers = self.request("GET", path, **kwargs)
        return body, headers


def _backend_ips(expected_min: int = 2) -> list[str]:
    values: list[str] = []
    for item in socket.getaddrinfo("backend", 8000, socket.AF_INET, socket.SOCK_STREAM):
        ip = item[4][0]
        if ip not in values:
            values.append(ip)
    if len(values) < expected_min:
        raise DrillError(f"backend DNS returned {len(values)} unique IPv4 address(es)")
    return values


def _captcha_answer(image_value: str) -> str:
    _, _, encoded = image_value.partition(",")
    svg = base64.b64decode(encoded).decode("utf-8")
    answer = "".join(re.findall(r">([A-Z2-9])</text>", svg))
    if len(answer) != 4:
        raise DrillError("could not decode the synthetic login captcha")
    return answer


def _login_admin(client: ApiClient) -> str:
    account = os.environ["ADMIN_ACCOUNT"]
    password = os.environ["ADMIN_PASSWORD"]
    payload = client.json(
        "POST", "/auth/login/teacher", json_body={"account": account, "password": password}
    )
    token = payload.get("access_token")
    if not token:
        raise DrillError("admin login did not return an access token")
    return str(token)


def _login_student(client: ApiClient, password: str) -> str:
    captcha = client.json("GET", "/auth/captcha")
    captcha_id = str(captcha["captchaId"])
    answer = _captcha_answer(str(captcha["image"]))
    payload = client.json(
        "POST",
        "/auth/login/student",
        json_body={
            "school": SYNTHETIC_SCHOOL,
            "studentId": SYNTHETIC_STUDENT_ID,
            "password": password,
            "captchaId": captcha_id,
            "captcha": answer,
        },
    )
    token = payload.get("access_token")
    if not token:
        raise DrillError("student login did not return an access token")
    return str(token)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temp, 0o644)
    temp.replace(path)


def _load_state() -> dict[str, Any]:
    if not STATE_FILE.is_file():
        raise DrillError(f"state file does not exist: {STATE_FILE}")
    return json.loads(STATE_FILE.read_text(encoding="utf-8"))


def _capture_text(part: Any) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        return str(part.get_payload())
    charset = part.get_content_charset() or "utf-8"
    return payload.decode(charset, "replace")


def _read_capture_messages(capture_dir: Path = CAPTURE_DIR) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    messages_dir = capture_dir / "messages"
    if not messages_dir.exists():
        return messages
    for path in sorted(messages_dir.glob("*.eml")):
        raw = path.read_bytes()
        parsed = email.message_from_bytes(raw)
        if parsed.is_multipart():
            text = "\n".join(
                _capture_text(part)
                for part in parsed.walk()
                if part.get_content_type().startswith("text/")
            )
        else:
            text = _capture_text(parsed)
        subject = str(make_header(decode_header(str(parsed.get("Subject", "")))))
        recipient = str(make_header(decode_header(str(parsed.get("To", "")))))
        messages.append(
            {
                "file": path.name,
                "subject": subject,
                "recipient": recipient,
                "text": text,
                "sha256": _sha256(raw),
            }
        )
    return messages


def _wait_for_message(
    predicate: Any,
    *,
    start_count: int,
    timeout: float = 40.0,
    description: str,
    capture_dir: Path = CAPTURE_DIR,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        messages = _read_capture_messages(capture_dir)[start_count:]
        for message in messages:
            if predicate(message):
                return message
        time.sleep(0.5)
    raise DrillError(f"timed out waiting for SMTP capture: {description}")


def _read_tls_events(capture_dir: Path = CAPTURE_DIR) -> list[dict[str, Any]]:
    path = capture_dir / "events.jsonl"
    if not path.exists():
        return []
    events: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            events.append(json.loads(line))
    return events


def _check_smtp_tls(events: list[dict[str, Any]], min_messages: int = 2) -> dict[str, Any]:
    captured = [event for event in events if event.get("event") == "smtp_message_captured"]
    if len(captured) < min_messages:
        raise DrillError(f"expected at least {min_messages} captured SMTP messages, got {len(captured)}")
    for event in captured:
        if event.get("tls", {}).get("enabled") is not True:
            raise DrillError("a captured SMTP message was not transported over TLS")
        if event.get("tls", {}).get("version") not in {"TLSv1.2", "TLSv1.3"}:
            raise DrillError("unexpected SMTP TLS protocol version")
        auth = event.get("auth", {})
        if auth.get("mode") != "required" or auth.get("advertised") is not True:
            raise DrillError("authenticated SMTP capture did not advertise auth")
        if auth.get("authenticated") is not True or auth.get("attempts") != 1:
            raise DrillError("SMTP AUTH was not validated exactly once")
    return {
        "capturedMessageCount": len(captured),
        "tlsVersions": sorted({str(event["tls"]["version"]) for event in captured}),
        "cipherSuites": sorted({str(event["tls"].get("cipher")) for event in captured}),
        "authModes": sorted({str(event["auth"]["mode"]) for event in captured}),
        "authMechanisms": sorted({str(event["auth"].get("mechanism")) for event in captured}),
        "allAuthValidated": True,
        "allTls": True,
    }


def _wait_for_noauth_event(start_count: int, timeout: float = 30.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        events = [
            event
            for event in _read_tls_events(NOAUTH_CAPTURE_DIR)
            if event.get("event") == "smtp_message_captured"
        ]
        if len(events) > start_count:
            return events[start_count]
        time.sleep(0.25)
    raise DrillError("timed out waiting for the unauthenticated SMTP probe")


async def _probe_unauthenticated_smtp() -> dict[str, Any]:
    before = len(
        [
            event
            for event in _read_tls_events(NOAUTH_CAPTURE_DIR)
            if event.get("event") == "smtp_message_captured"
        ]
    )
    service = EmailService(
        smtp_host="smtp-capture-noauth",
        smtp_port=587,
        smtp_username="",
        smtp_password="",
        smtp_tls_mode="starttls",
        smtp_allow_invalid_certs=False,
        sender_address="no-reply@drill.invalid",
    )
    sent = await service.send_message(
        "student@drill.invalid",
        "隔离 SMTP 免认证探针",
        "synthetic no-auth probe",
    )
    if not sent:
        raise DrillError("unauthenticated SMTP probe failed")
    event = _wait_for_noauth_event(before)
    tls = event.get("tls", {})
    auth = event.get("auth", {})
    if tls.get("enabled") is not True:
        raise DrillError("unauthenticated SMTP probe did not use TLS")
    if auth.get("mode") != "none" or auth.get("advertised") is not False:
        raise DrillError("no-auth capture unexpectedly advertised authentication")
    if auth.get("attempts") != 0 or auth.get("authenticated") is not False:
        raise DrillError("no-auth client attempted SMTP AUTH")
    verify_paths = ssl.get_default_verify_paths()
    if not verify_paths.cafile:
        raise DrillError("no-auth probe did not load a CA file")
    return {
        "sent": True,
        "tls": {"version": tls.get("version"), "cipher": tls.get("cipher")},
        "authAdvertised": False,
        "authAttempts": 0,
        "certificateVerification": True,
        "caFileLoaded": True,
    }


def _wait_resumable(
    client: ApiClient, upload_id: str, token: str, timeout: float = 30.0
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = client.json("GET", f"/submissions/resumable/{upload_id}", token=token)
        if last.get("status") == "completed":
            return last
        time.sleep(0.25)
    raise DrillError(f"resumable completion did not settle: {last.get('status')}")


def _poll_export(client: ApiClient, job_id: str, token: str, timeout: float = 90.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = client.json("GET", f"/export-jobs/{job_id}", token=token)
        if last.get("status") in {"succeeded", "partial", "failed", "cancelled", "expired"}:
            return last
        time.sleep(0.5)
    raise DrillError(f"export job did not settle: {last.get('status')}")


def _verify_zip_download(client: ApiClient, job: dict[str, Any], token: str) -> dict[str, Any]:
    if job.get("status") not in {"succeeded", "partial"} or not job.get("downloadable"):
        raise DrillError(f"export artifact is not downloadable: status={job.get('status')}")
    token_payload = client.json(
        "POST", f"/export-jobs/{job['id']}/download-token", token=token
    )
    url = str(token_payload["url"])
    if not url.startswith("/api/"):
        raise DrillError("export download URL did not use the expected /api prefix")
    # ``url`` is an absolute /api path for the public origin, while ``client``
    # is normally based at /api for ordinary API calls.
    public_client = ApiClient(FRONTEND_ORIGIN)
    archive_bytes, headers = public_client.download(url, timeout=120.0)
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        if archive.testzip() is not None:
            raise DrillError("async export ZIP failed CRC verification")
        names = archive.namelist()
        manifest_name = next((name for name in names if name.endswith("manifest.json")), None)
        if manifest_name is None:
            raise DrillError("async export ZIP has no manifest.json")
        manifest = json.loads(archive.read(manifest_name).decode("utf-8"))
        files = manifest.get("files", [])
        for item in files:
            if not item.get("sha256"):
                continue
            name = str(item.get("name") or item.get("path") or "")
            candidates = [candidate for candidate in names if candidate.endswith("/" + name) or candidate.endswith(name)]
            if not candidates:
                raise DrillError("manifest file is missing from the async export ZIP")
            actual = hashlib.sha256(archive.read(candidates[0])).hexdigest()
            if actual != item["sha256"]:
                raise DrillError("async export file checksum differs from its manifest")
    reused_status, _, _ = public_client.request(
        "GET", url, expected=(410,), timeout=30.0
    )
    return {
        "zipBytes": len(archive_bytes),
        "zipEntries": len(names),
        "manifestFiles": len(files),
        "crc": "ok",
        "oneTimeDownloadReusedStatus": reused_status,
        "mediaType": headers.get("content-type"),
    }


def _create_export_and_verify(
    create_client: ApiClient,
    poll_client: ApiClient,
    download_client: ApiClient,
    admin_token: str,
    assignment_id: str,
) -> dict[str, Any]:
    created = create_client.json(
        "POST",
        "/export-jobs",
        token=admin_token,
        json_body={
            "scopeType": "assignment",
            "scopeId": assignment_id,
            "exportType": "archive",
        },
    )
    job = _poll_export(poll_client, str(created["id"]), admin_token)
    verified = _verify_zip_download(download_client, job, admin_token)
    return {"jobId": job["id"], "status": job["status"], **verified}


def command_init(args: argparse.Namespace) -> dict[str, Any]:
    del args
    admin = ApiClient(FRONTEND_API)
    admin_token = _login_admin(admin)
    backend_ips = _backend_ips(2)
    backend_a = ApiClient(f"http://{backend_ips[0]}:8000")
    backend_b = ApiClient(f"http://{backend_ips[1]}:8000")

    clazz = admin.json(
        "POST",
        "/classes",
        token=admin_token,
        json_body={"school": SYNTHETIC_SCHOOL, "grade": "2026", "major": "部署演练"},
    )
    course = admin.json(
        "POST",
        "/courses",
        token=admin_token,
        json_body={"semester": "2026 冬", "name": "隔离部署课程", "classId": clazz["id"]},
    )
    student_password = os.environ["DRILL_STUDENT_PASSWORD"]
    student_new_password = os.environ["DRILL_STUDENT_NEW_PASSWORD"]
    student = admin.json(
        "POST",
        f"/classes/{clazz['id']}/students",
        token=admin_token,
        json_body={
            "studentId": SYNTHETIC_STUDENT_ID,
            "name": "隔离学生",
            "email": SYNTHETIC_EMAIL,
            "password": student_password,
        },
    )
    deadline = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    assignment = admin.json(
        "POST",
        "/assignments",
        token=admin_token,
        json_body={
            "title": "隔离部署续传作业",
            "content": "仅用于本地 Compose 演练",
            "courseId": course["id"],
            "allowedFileTypes": [".pdf"],
            "maxFileSizeMB": 5,
            "deadline": deadline,
        },
    )

    noauth_probe = asyncio.run(_probe_unauthenticated_smtp())
    student_token = _login_student(admin, student_password)
    captured_before = len(_read_capture_messages())
    send_result = admin.json(
        "POST",
        "/auth/email/send-code",
        token=student_token,
        json_body={"email": SYNTHETIC_EMAIL},
    )
    if send_result.get("status") != "ok":
        raise DrillError("email verification code request did not succeed")
    code_message = _wait_for_message(
        lambda item: "邮箱验证码" in item["subject"] and SYNTHETIC_EMAIL in item["recipient"],
        start_count=captured_before,
        description="email verification code",
    )
    code_match = re.search(r"验证码为[：:]\s*(\d{6})", code_message["text"])
    if code_match is None:
        raise DrillError("captured verification email has no six-digit code")
    verification_code = code_match.group(1)
    verified = admin.json(
        "POST",
        "/auth/email/verify",
        token=student_token,
        json_body={"code": verification_code, "newPassword": student_new_password},
    )
    student_token = str(verified["access_token"])

    payload = (b"PDF synthetic drill payload\n" + bytes(range(256))) * 20500
    payload = payload[: 5 * 1024 * 1024]
    digest = _sha256(payload)
    operation_id = f"drill-{uuid.uuid4().hex}"
    session = backend_a.json(
        "POST",
        "/submissions/resumable",
        token=student_token,
        json_body={
            "assignmentId": assignment["id"],
            "operationId": operation_id,
            "files": [
                {
                    "clientId": "drill-file-1",
                    "name": "drill-resume.pdf",
                    "size": len(payload),
                    "lastModified": 1765728000000,
                    "type": "application/pdf",
                    "sha256": digest,
                }
            ],
        },
    )
    upload_id = str(session["uploadId"])
    file_spec = session["files"][0]
    file_id = str(file_spec["fileId"])
    chunk_size = int(file_spec["chunkSize"])
    first_chunk = payload[:chunk_size]
    second_chunk = payload[chunk_size:]
    if not second_chunk:
        raise DrillError("drill payload did not span multiple resumable chunks")
    backend_a.json(
        "PUT",
        f"/submissions/resumable/{upload_id}/files/{file_id}/chunks/0",
        token=student_token,
        data=first_chunk,
        headers={
            "Content-Type": "application/octet-stream",
            "X-Chunk-SHA256": _sha256(first_chunk),
        },
    )
    resumed = backend_b.json("GET", f"/submissions/resumable/{upload_id}", token=student_token)
    if resumed.get("files", [{}])[0].get("uploadedChunks") != [0]:
        raise DrillError("second backend did not observe the first backend's uploaded chunk")
    backend_b.json(
        "PUT",
        f"/submissions/resumable/{upload_id}/files/{file_id}/chunks/1",
        token=student_token,
        data=second_chunk,
        headers={
            "Content-Type": "application/octet-stream",
            "X-Chunk-SHA256": _sha256(second_chunk),
        },
    )

    captured_before_notice = len(_read_capture_messages())

    def finish(client: ApiClient) -> tuple[int, Any]:
        status, body, _ = client.request(
            "POST",
            f"/submissions/resumable/{upload_id}/complete",
            token=student_token,
            json_body={"comment": "隔离双实例并发完成与共享锁演练"},
            expected=(200, 202),
            timeout=180.0,
        )
        return status, json.loads(body)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        completions = list(pool.map(finish, (backend_a, backend_b)))
    completion_statuses = sorted(status for status, _ in completions)
    receipt: Optional[dict[str, Any]] = None
    for status, payload_json in completions:
        if status == 200 and isinstance(payload_json.get("submission"), dict):
            receipt = payload_json["submission"]
            break
    if receipt is None:
        completed_session = _wait_resumable(backend_a, upload_id, student_token)
        receipt = completed_session.get("latestReceipt")
    if not isinstance(receipt, dict):
        raise DrillError("resumable completion did not yield a submission receipt")
    submission_id = str(receipt["id"])
    storage_id = str(receipt["files"][0]["storageId"])

    downloads: dict[str, Any] = {}
    for label, client in (("backendA", backend_a), ("backendB", backend_b)):
        downloaded, _ = client.download(
            f"/submissions/{submission_id}/file?{urllib.parse.urlencode({'storageId': storage_id})}",
            token=student_token,
        )
        if downloaded != payload:
            raise DrillError(f"{label} attachment bytes differ from the uploaded payload")
        downloads[label] = {"bytes": len(downloaded), "sha256": _sha256(downloaded)}
    submissions = backend_b.json("GET", "/submissions", token=student_token)
    own_submissions = [item for item in submissions if item.get("id") == submission_id]
    if len(own_submissions) != 1:
        raise DrillError("shared database did not return exactly one submission")

    notice = _wait_for_message(
        lambda item: "作业提交成功通知" in item["subject"] and SYNTHETIC_EMAIL in item["recipient"],
        start_count=captured_before_notice,
        timeout=60.0,
        description="submission success notice",
    )
    if "drill-resume.pdf" not in notice["text"]:
        raise DrillError("submission notice does not contain the synthetic filename")
    smtp_tls = _check_smtp_tls(_read_tls_events(), min_messages=2)

    export = _create_export_and_verify(admin, backend_b, admin, admin_token, str(assignment["id"]))
    state = {
        "createdAt": _now(),
        "classId": clazz["id"],
        "courseId": course["id"],
        "studentId": student["id"],
        "assignmentId": assignment["id"],
        "submissionId": submission_id,
        "storageId": storage_id,
        "fileSha256": digest,
        "fileBytes": len(payload),
        "operationId": operation_id,
        "backendIps": backend_ips,
    }
    evidence = {
        "stage": "init",
        "completedAt": _now(),
        "health": admin.json("GET", "/health"),
        "backendDns": backend_ips,
        "records": {key: state[key] for key in ("classId", "courseId", "studentId", "assignmentId", "submissionId")},
        "resumable": {
            "uploadId": upload_id,
            "chunkSize": chunk_size,
            "chunks": 2,
            "firstChunkBackend": backend_ips[0],
            "resumeAndSecondChunkBackend": backend_ips[1],
            "concurrentCompletionStatuses": completion_statuses,
            "singleSubmission": True,
        },
        "sharedAttachmentDownloads": downloads,
        "smtp": {
            "verificationMail": True,
            "submissionMail": True,
            "authenticatedTls": smtp_tls,
            "unauthenticatedTls": noauth_probe,
            "recipientsAreSyntheticInvalid": True,
        },
        "asyncExport": export,
        "assertions": {
            "emailVerifiedOverCapturedStartTls": True,
            "authenticatedAndUnauthenticatedSmtpTls": True,
            "resumeAcrossInstances": True,
            "sharedVolume": True,
            "sharedDatabase": True,
            "completionLockRaceSafe": True,
            "asyncWorkerAndOneTimeDownload": True,
        },
    }
    _write_json_atomic(STATE_FILE, state)
    _write_json_atomic(EVIDENCE_FILE, evidence)
    return evidence


def command_health(args: argparse.Namespace) -> dict[str, Any]:
    client = ApiClient(FRONTEND_API)
    expected_min = int(args.expected_backends)
    ips = _backend_ips(expected_min)
    direct = {}
    for ip in ips:
        direct[ip] = ApiClient(f"http://{ip}:8000").json("GET", "/health")
    frontend_results: list[int] = []
    for _ in range(12):
        status, _, _ = client.request("GET", "/health")
        frontend_results.append(status)
    result = {
        "stage": "health",
        "completedAt": _now(),
        "expectedBackends": expected_min,
        "backendDnsCount": len(ips),
        "backendDns": ips,
        "directHealth": direct,
        "frontendProxyHealthStatuses": frontend_results,
    }
    if len(ips) < expected_min or any(status != 200 for status in frontend_results):
        raise DrillError("health or DNS expectation was not met")
    _write_json_atomic(EVIDENCE_FILE, result)
    return result


def command_verify_failover(args: argparse.Namespace) -> dict[str, Any]:
    del args
    state = _load_state()
    admin = ApiClient(FRONTEND_API)
    admin_token = _login_admin(admin)
    student = ApiClient(FRONTEND_API)
    student_token = _login_student(student, os.environ["DRILL_STUDENT_NEW_PASSWORD"])
    health_statuses = [student.request("GET", "/health")[0] for _ in range(8)]
    assignment = student.json("GET", "/assignments", token=student_token)
    if not any(item.get("id") == state["assignmentId"] for item in assignment):
        raise DrillError("assignment is not readable through the surviving proxy path")
    submissions = student.json("GET", "/submissions", token=student_token)
    matching = [item for item in submissions if item.get("id") == state["submissionId"]]
    if len(matching) != 1:
        raise DrillError("submission is not readable through the surviving proxy path")
    payload, _ = student.download(
        f"/submissions/{state['submissionId']}/file?"
        f"{urllib.parse.urlencode({'storageId': state['storageId']})}",
        token=student_token,
    )
    if _sha256(payload) != state["fileSha256"]:
        raise DrillError("attachment checksum differs after one backend failure")
    jobs = admin.json("GET", "/export-jobs", token=admin_token)
    if not isinstance(jobs.get("items"), list):
        raise DrillError("export job list is unavailable after backend failure")
    result = {
        "stage": "single-backend-failure",
        "completedAt": _now(),
        "frontendHealthStatuses": health_statuses,
        "assignmentReadable": True,
        "submissionReadable": True,
        "attachmentReadable": True,
        "attachmentBytes": len(payload),
        "attachmentSha256": _sha256(payload),
        "exportHistoryReadable": True,
    }
    _write_json_atomic(EVIDENCE_FILE, result)
    return result


def command_verify_restored(args: argparse.Namespace) -> dict[str, Any]:
    del args
    state = _load_state()
    admin = ApiClient(FRONTEND_API)
    admin_token = _login_admin(admin)
    student = ApiClient(FRONTEND_API)
    student_token = _login_student(student, os.environ["DRILL_STUDENT_NEW_PASSWORD"])
    assignment = student.json("GET", "/assignments", token=student_token)
    matching_assignments = [item for item in assignment if item.get("id") == state["assignmentId"]]
    submissions = student.json("GET", "/submissions", token=student_token)
    matching_submissions = [item for item in submissions if item.get("id") == state["submissionId"]]
    if len(matching_assignments) != 1 or len(matching_submissions) != 1:
        raise DrillError("restored database does not expose the expected synthetic records")
    payload, _ = student.download(
        f"/submissions/{state['submissionId']}/file?"
        f"{urllib.parse.urlencode({'storageId': state['storageId']})}",
        token=student_token,
    )
    if len(payload) != state["fileBytes"] or _sha256(payload) != state["fileSha256"]:
        raise DrillError("restored attachment bytes/checksum differ from the source drill")
    export = _create_export_and_verify(admin, admin, admin, admin_token, str(state["assignmentId"]))
    result = {
        "stage": "restored-stack",
        "completedAt": _now(),
        "loginAdmin": True,
        "loginStudent": True,
        "assignmentPresent": True,
        "submissionPresent": True,
        "attachmentBytes": len(payload),
        "attachmentSha256": _sha256(payload),
        "asyncExportAfterRestore": export,
    }
    _write_json_atomic(EVIDENCE_FILE, result)
    return result


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("init", "health", "verify-failover", "verify-restored"))
    parser.add_argument("--expected-backends", type=int, default=2)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = _parser().parse_args(argv)
    commands = {
        "init": command_init,
        "health": command_health,
        "verify-failover": command_verify_failover,
        "verify-restored": command_verify_restored,
    }
    try:
        result = commands[args.command](args)
    except Exception as exc:
        failure = {
            "stage": args.command,
            "failedAt": _now(),
            "errorType": type(exc).__name__,
            "error": str(exc),
        }
        _write_json_atomic(EVIDENCE_FILE, failure)
        print(json.dumps(failure, ensure_ascii=False, sort_keys=True))
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
