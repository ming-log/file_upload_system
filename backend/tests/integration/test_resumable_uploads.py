"""断点续传：恢复、权限、校验、幂等完成、过期清理与旧接口兼容。

测试只使用 mktemp 下的独立 SQLite、暂存目录、FakeStorage 和假邮件，不读取项目
``.env``，也不会访问生产服务或真实学生数据。
"""

from __future__ import annotations

import hashlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine

from app.adapters.email_service import EmailService
from app.adapters.storage_service import FakeStorageService
from app.api.deps import get_email_service, get_repository, get_storage_service, now_provider
from app.api.routes.resumable_uploads import get_resumable_upload_service
from app.db import create_all, create_db_engine, create_session_factory
from app.main import create_app
from app.repository import Repository
from app.services.auth_service import AuthService
from app.services.password_service import hash_password
from app.services.resumable_upload_service import ResumableUploadService
from app.services.transfer_service import TransferLimits, get_transfer_limits

PASSWORD = "resume-pass-123"
NOW = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
CHUNK = 4


async def _noop_sleep(_seconds: float) -> None:
    return None


class RecordingEmail(EmailService):
    def __init__(self) -> None:
        super().__init__(sender=self._sender, sleep=_noop_sleep, max_retries=0)
        self.messages: list[str] = []
        self._lock = threading.Lock()

    async def _sender(self, _recipient: str | None, body: str) -> None:
        with self._lock:
            self.messages.append(body)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


class World:
    def __init__(self, engine: Engine, tmp_path: Path) -> None:
        self.engine = engine
        self.tmp_path = tmp_path
        factory = create_session_factory(engine)
        with factory() as session:
            self.repo = Repository(session)
            with self.repo.transaction():
                teacher = self.repo.create_user(
                    role="teacher",
                    account="teacher",
                    name="教师",
                    email="teacher@example.com",
                    password=hash_password(PASSWORD),
                )
                clazz = self.repo.create_class(
                    school="测试大学", grade="2026", major="软件工程", teacher_id=teacher.id
                )
                course = self.repo.create_course(
                    semester="2026秋", name="断点课程", class_id=clazz.id, teacher_id=teacher.id
                )
                assignment = self.repo.create_assignment(
                    title="大文件作业",
                    content="请上传两个文件",
                    course_id=course.id,
                    allowed_extensions=[".pdf"],
                    max_file_size_mb=1,
                    deadline=datetime(2026, 12, 15, 10, 0),
                )
                student = self.repo.create_user(
                    role="student",
                    account="S001",
                    name="学生甲",
                    email="s1@example.com",
                    password=hash_password(PASSWORD),
                    student_id="S001",
                    class_id=clazz.id,
                )
                student.email_verified = True
                peer = self.repo.create_user(
                    role="student",
                    account="S002",
                    name="学生乙",
                    email="s2@example.com",
                    password=hash_password(PASSWORD),
                    student_id="S002",
                    class_id=clazz.id,
                )
                peer.email_verified = True
                other_teacher = self.repo.create_user(
                    role="teacher",
                    account="other-teacher",
                    name="其他教师",
                    email="other@example.com",
                    password=hash_password(PASSWORD),
                )
                other_class = self.repo.create_class(
                    school="另一大学", grade="2026", major="数学", teacher_id=other_teacher.id
                )
                outsider = self.repo.create_user(
                    role="student",
                    account="S900",
                    name="外班学生",
                    email="s900@example.com",
                    password=hash_password(PASSWORD),
                    student_id="S900",
                    class_id=other_class.id,
                )
                outsider.email_verified = True
            self.teacher_id = teacher.id
            self.course_id = course.id
            self.assignment_id = assignment.id
            self.student_id = student.id
            self.peer_id = peer.id
            self.outsider_id = outsider.id
            result = AuthService(self.repo).login_student(
                "测试大学", "S001", PASSWORD, NOW
            )
            assert result.token
            self.student_token = result.token
            peer_result = AuthService(self.repo).login_student(
                "测试大学", "S002", PASSWORD, NOW
            )
            assert peer_result.token
            self.peer_token = peer_result.token
            outside_result = AuthService(self.repo).login_student(
                "另一大学", "S900", PASSWORD, NOW
            )
            assert outside_result.token
            self.outsider_token = outside_result.token


@pytest.fixture()
def harness(tmp_path: Path) -> Iterator[dict[str, Any]]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'business.db'}")
    create_all(engine)
    world = World(engine, tmp_path)
    storage = FakeStorageService()
    email = RecordingEmail()
    limits = TransferLimits(
        max_files=5,
        total_bytes=8,
        upload_temp_dir=str(tmp_path / "upload-temp"),
        chunk_size=4,
        resumable_chunk_bytes=CHUNK,
        resumable_max_chunks=20,
        resumable_ttl_seconds=60,
        max_comment_chars=100,
    )
    service = ResumableUploadService(limits, clock=lambda: time.time())
    factory = create_session_factory(engine)

    def repository_dependency():
        session = factory()
        try:
            yield Repository(session)
        finally:
            session.close()

    app = create_app()
    app.dependency_overrides[get_repository] = repository_dependency
    app.dependency_overrides[get_storage_service] = lambda: storage
    app.dependency_overrides[get_email_service] = lambda: email
    app.dependency_overrides[now_provider] = lambda: NOW
    app.dependency_overrides[get_transfer_limits] = lambda: limits
    app.dependency_overrides[get_resumable_upload_service] = lambda: service
    with TestClient(app) as client:
        yield {
            "client": client,
            "world": world,
            "factory": factory,
            "storage": storage,
            "email": email,
            "limits": limits,
            "service": service,
        }
    engine.dispose()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _create(
    client: TestClient,
    world: World,
    files: list[tuple[str, bytes]],
    *,
    operation_id: str = "op-a",
    token: str | None = None,
) -> Any:
    body = {
        "assignmentId": world.assignment_id,
        "operationId": operation_id,
        "files": [
            {
                "clientId": f"client-{index}",
                "name": name,
                "size": len(data),
                "lastModified": 1700000000000 + index,
                "type": "application/pdf",
                "sha256": _sha(data),
            }
            for index, (name, data) in enumerate(files)
        ],
    }
    return client.post(
        "/submissions/resumable",
        headers=_auth(token or world.student_token),
        json=body,
    )


def _put_chunk(
    client: TestClient,
    world: World,
    upload_id: str,
    file_id: str,
    index: int,
    data: bytes,
    *,
    token: str | None = None,
    digest: str | None = None,
) -> Any:
    return client.put(
        f"/submissions/resumable/{upload_id}/files/{file_id}/chunks/{index}",
        headers={
            **_auth(token or world.student_token),
            "Content-Type": "application/octet-stream",
            "X-Chunk-SHA256": digest or _sha(data),
        },
        content=data,
    )


def _upload_all(
    client: TestClient,
    world: World,
    session: dict[str, Any],
    files: list[tuple[str, bytes]],
    *,
    token: str | None = None,
) -> None:
    for file_spec, (_, data) in zip(session["files"], files):
        for index in range(file_spec["chunkCount"]):
            start = index * file_spec["chunkSize"]
            response = _put_chunk(
                client,
                world,
                session["uploadId"],
                file_spec["fileId"],
                index,
                data[start : start + file_spec["chunkSize"]],
                token=token,
            )
            assert response.status_code == 200, response.text


def test_create_resume_query_and_legacy_multipart_compatibility(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    world: World = harness["world"]
    service: ResumableUploadService = harness["service"]
    assert not service.db_path.exists()
    payload = b"abcdefghij"
    created = _create(client, world, [("report.pdf", payload)])
    assert created.status_code == 200, created.text
    session = created.json()
    assert session["status"] == "open"
    assert Path(service.db_path).exists()

    file_spec = session["files"][0]
    first = _put_chunk(client, world, session["uploadId"], file_spec["fileId"], 0, payload[:4])
    assert first.status_code == 200, first.text
    duplicate = _put_chunk(client, world, session["uploadId"], file_spec["fileId"], 0, payload[:4])
    assert duplicate.status_code == 200
    assert duplicate.json()["duplicate"] is True

    # 新的服务实例读取同一个共享暂存目录，模拟进程重启后的已传分片查询。
    second_service = ResumableUploadService(harness["limits"], clock=lambda: time.time())
    resumed = client.get(
        f"/submissions/resumable/{session['uploadId']}",
        headers=_auth(world.student_token),
    )
    assert resumed.status_code == 200
    assert resumed.json()["files"][0]["uploadedChunks"] == [0]
    assert second_service.get(session["uploadId"], world.student_id)["uploadedBytes"] == 4

    _upload_all(client, world, session, [("report.pdf", payload)])
    assert second_service.verify(session["uploadId"], world.student_id)["verified"] is True
    completed = client.post(
        f"/submissions/resumable/{session['uploadId']}/complete",
        headers=_auth(world.student_token),
        json={"comment": "断点完成"},
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["submission"]["files"][0]["resumableUploadId"] == session["uploadId"]

    legacy = client.post(
        f"/assignments/{world.assignment_id}/submissions",
        headers=_auth(world.student_token),
        files=[("files", ("small.pdf", b"legacy", "application/pdf"))],
        data={"comment": "旧方式"},
    )
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["files"][0]["name"] == "small.pdf"

    missing = client.get(
        f"/submissions/resumable/{'x' * 32}", headers=_auth(world.student_token)
    )
    assert missing.status_code == 404
    assert missing.json()["detail"]["error_code"] == "RESUME_UPLOAD_NOT_FOUND"


def test_permissions_and_cross_file_mixing_are_rejected(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    world: World = harness["world"]
    payload = b"abcdefgh"
    created = _create(client, world, [("report.pdf", payload)]).json()
    upload_id = created["uploadId"]
    file_id = created["files"][0]["fileId"]

    other_student = client.get(
        f"/submissions/resumable/{upload_id}", headers=_auth(world.peer_token)
    )
    assert other_student.status_code == 404

    outsider = _create(
        client,
        world,
        [("report.pdf", payload)],
        token=world.outsider_token,
    )
    assert outsider.status_code == 403

    assert _put_chunk(client, world, upload_id, file_id, 0, payload[:4]).status_code == 200
    # 同一序号重传不同内容不能覆盖已落盘分片。
    conflict = _put_chunk(client, world, upload_id, file_id, 0, b"WXYZ")
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["error_code"] == "CHUNK_CONFLICT"

    wrong_index = _put_chunk(client, world, upload_id, file_id, 99, b"abc")
    assert wrong_index.status_code == 422
    assert wrong_index.json()["detail"]["error_code"] == "INVALID_CHUNK_INDEX"

    # 使用另一个文件 ID 不能把分片混入当前文件。
    unknown_file = _put_chunk(client, world, upload_id, "not-this-file", 1, payload[4:])
    assert unknown_file.status_code == 404
    assert unknown_file.json()["detail"]["error_code"] == "RESUME_FILE_NOT_FOUND"

    same_op_new_files = _create(
        client,
        world,
        [("other.pdf", b"other")],
        operation_id="op-a",
    )
    assert same_op_new_files.status_code == 409
    assert same_op_new_files.json()["detail"]["error_code"] == "RESUME_OPERATION_CONFLICT"


def test_bad_and_missing_chunks_and_whole_digest_validation(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    world: World = harness["world"]
    payload = b"abcdefghij"
    created = _create(client, world, [("report.pdf", payload)]).json()
    upload_id = created["uploadId"]
    file_spec = created["files"][0]
    file_id = file_spec["fileId"]

    bad_digest = _put_chunk(
        client,
        world,
        upload_id,
        file_id,
        0,
        payload[:4],
        digest=_sha(b"wrong"),
    )
    assert bad_digest.status_code == 422
    assert bad_digest.json()["detail"]["error_code"] == "CHUNK_DIGEST_MISMATCH"

    wrong_size = _put_chunk(client, world, upload_id, file_id, 0, payload[:3])
    assert wrong_size.status_code == 422
    assert wrong_size.json()["detail"]["error_code"] == "INVALID_CHUNK_SIZE"

    _put_chunk(client, world, upload_id, file_id, 0, payload[:4])
    incomplete = client.post(
        f"/submissions/resumable/{upload_id}/complete",
        headers=_auth(world.student_token),
        json={"comment": ""},
    )
    assert incomplete.status_code == 409
    assert incomplete.json()["detail"]["error_code"] == "RESUME_INCOMPLETE"

    # 失败完成后可继续上传并通过整单校验。
    _put_chunk(client, world, upload_id, file_id, 1, payload[4:8])
    _put_chunk(client, world, upload_id, file_id, 2, payload[8:])
    verified = client.post(
        f"/submissions/resumable/{upload_id}/verify",
        headers=_auth(world.student_token),
    )
    assert verified.status_code == 200, verified.text
    assert verified.json()["verified"] is True

    # 创建时声明错误整文件摘要：分片各自正确，完成阶段仍必须拒绝。
    bad_whole = _create(
        client,
        world,
        [("bad.pdf", payload)],
        operation_id="op-bad-whole",
    )
    assert bad_whole.status_code == 200
    bad_session = bad_whole.json()
    bad_spec = bad_session["files"][0]
    for index in range(bad_spec["chunkCount"]):
        _put_chunk(
            client,
            world,
            bad_session["uploadId"],
            bad_spec["fileId"],
            index,
            payload[index * CHUNK : (index + 1) * CHUNK],
        )
    # 篡改扩展元数据中的整文件摘要，模拟客户端选错文件。
    with harness["factory"]() as session:
        repo = Repository(session)
        conn = harness["service"]._connect()
        conn.execute(
            "UPDATE resumable_files SET sha256=? WHERE session_id=?",
            (_sha(b"different whole file"), bad_session["uploadId"]),
        )
        conn.commit()
        conn.close()
        _ = repo
    rejected = client.post(
        f"/submissions/resumable/{bad_session['uploadId']}/complete",
        headers=_auth(world.student_token),
        json={"comment": ""},
    )
    assert rejected.status_code == 409
    assert rejected.json()["detail"]["error_code"] == "FILE_DIGEST_MISMATCH"


def test_duplicate_completion_is_idempotent_and_notifies_once(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    world: World = harness["world"]
    email: RecordingEmail = harness["email"]
    payload = b"abcdefgh"
    session = _create(client, world, [("report.pdf", payload)]).json()
    _upload_all(client, world, session, [("report.pdf", payload)])

    first = client.post(
        f"/submissions/resumable/{session['uploadId']}/complete",
        headers=_auth(world.student_token),
        json={"comment": "只通知一次"},
    )
    second = client.post(
        f"/submissions/resumable/{session['uploadId']}/complete",
        headers=_auth(world.student_token),
        json={"comment": "重试不得改变"},
    )
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json()["submission"]["id"] == second.json()["submission"]["id"]
    assert second.json()["submission"]["submittedAt"] == first.json()["submission"]["submittedAt"]
    assert len(email.messages) == 1

    with harness["factory"]() as db:
        repo = Repository(db)
        submissions = repo.list_submissions(student_id=world.student_id)
        assert len(submissions) == 1
        assert submissions[0].comment == "只通知一次"


def test_expired_upload_and_cancel_cleanup(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    world: World = harness["world"]
    service: ResumableUploadService = harness["service"]
    payload = b"abcdefgh"
    session = _create(client, world, [("report.pdf", payload)]).json()
    _put_chunk(client, world, session["uploadId"], session["files"][0]["fileId"], 0, payload[:4])
    session_dir = service.session_directory(session["uploadId"])
    assert session_dir.exists()

    # 取消会立即清理暂存文件并返回 410。
    cancelled = client.delete(
        f"/submissions/resumable/{session['uploadId']}",
        headers=_auth(world.student_token),
    )
    assert cancelled.status_code == 200
    assert not session_dir.exists()
    gone = client.get(
        f"/submissions/resumable/{session['uploadId']}",
        headers=_auth(world.student_token),
    )
    assert gone.status_code == 410

    # 用可控时钟让另一个会话超时，机会式清理同样删除暂存目录。
    clock = [time.time()]
    expiring_service = ResumableUploadService(harness["limits"], clock=lambda: clock[0])
    client.app.dependency_overrides[get_resumable_upload_service] = lambda: expiring_service
    expiring = _create(
        client, world, [("expire.pdf", payload)], operation_id="op-expire"
    ).json()
    expiring_dir = expiring_service.session_directory(expiring["uploadId"])
    assert expiring_dir.exists()
    clock[0] += harness["limits"].resumable_ttl_seconds + 1
    expired = client.get(
        f"/submissions/resumable/{expiring['uploadId']}",
        headers=_auth(world.student_token),
    )
    assert expired.status_code == 410
    assert expired.json()["detail"]["error_code"] == "RESUME_UPLOAD_EXPIRED"
    assert not expiring_dir.exists()


def test_newer_receipt_cannot_be_overwritten_by_old_upload(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    world: World = harness["world"]
    old_payload = b"old-old-old"
    new_payload = b"new-new-new"
    old_session = _create(
        client, world, [("report.pdf", old_payload)], operation_id="op-old"
    ).json()
    new_session = _create(
        client, world, [("report.pdf", new_payload)], operation_id="op-new"
    ).json()
    _upload_all(client, world, old_session, [("report.pdf", old_payload)])
    _upload_all(client, world, new_session, [("report.pdf", new_payload)])

    newer = client.post(
        f"/submissions/resumable/{new_session['uploadId']}/complete",
        headers=_auth(world.student_token),
        json={"comment": "新回执"},
    )
    assert newer.status_code == 200, newer.text
    stale = client.post(
        f"/submissions/resumable/{old_session['uploadId']}/complete",
        headers=_auth(world.student_token),
        json={"comment": "旧回执"},
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["error_code"] == "STALE_UPLOAD"
    with harness["factory"]() as db:
        repo = Repository(db)
        stored = repo.get_submission_for(world.student_id, world.assignment_id)
        assert stored is not None
        assert stored.comment == "新回执"
        assert stored.files[0]["resumableUploadId"] == new_session["uploadId"]


def test_create_limits_and_deadline_revalidation(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    world: World = harness["world"]
    total_limits = TransferLimits(
        max_files=5,
        total_bytes=8,
        upload_temp_dir=str(world.tmp_path / "upload-temp-total"),
        resumable_chunk_bytes=1024 * 1024,
        resumable_max_chunks=100,
        resumable_ttl_seconds=60,
        max_comment_chars=100,
    )
    client.app.dependency_overrides[get_transfer_limits] = lambda: total_limits
    client.app.dependency_overrides[get_resumable_upload_service] = (
        lambda: ResumableUploadService(total_limits, clock=lambda: time.time())
    )
    too_large = _create(
        client,
        world,
        [
            ("one.pdf", b"a" * (600 * 1024)),
            ("two.pdf", b"b" * (600 * 1024)),
        ],
        operation_id="op-total-limit",
    )
    assert too_large.status_code == 413, too_large.text
    assert too_large.json()["detail"]["error_code"] == "FILE_TOO_LARGE"

    client.app.dependency_overrides[get_transfer_limits] = lambda: harness["limits"]
    client.app.dependency_overrides[get_resumable_upload_service] = (
        lambda: harness["service"]
    )
    too_many_chunks = _create(
        client,
        world,
        [("chunks.pdf", b"a" * 200)],
        operation_id="op-chunk-limit",
    )
    assert too_many_chunks.status_code == 413
    assert too_many_chunks.json()["detail"]["error_code"] == "CHUNK_LIMIT_EXCEEDED"

    session = _create(
        client, world, [("deadline.pdf", b"abcdefgh")], operation_id="op-deadline"
    ).json()
    _upload_all(client, world, session, [("deadline.pdf", b"abcdefgh")])
    with harness["factory"]() as db:
        repo = Repository(db)
        assignment = repo.get_assignment(world.assignment_id)
        assert assignment is not None
        with repo.transaction():
            assignment.deadline = datetime(2026, 12, 13, 10, 0)
    expired = client.post(
        f"/submissions/resumable/{session['uploadId']}/complete",
        headers=_auth(world.student_token),
        json={"comment": "截止后"},
    )
    assert expired.status_code == 422
    assert expired.json()["detail"]["error_code"] == "DEADLINE_PASSED"
    with harness["factory"]() as db:
        assert Repository(db).get_submission_for(
            world.student_id, world.assignment_id
        ) is None


def test_concurrent_duplicate_completion_saves_and_notifies_once(
    harness: dict[str, Any],
) -> None:
    client: TestClient = harness["client"]
    world: World = harness["world"]
    email: RecordingEmail = harness["email"]
    payload = b"abcdefgh"
    session = _create(
        client, world, [("report.pdf", payload)], operation_id="op-concurrent"
    ).json()
    _upload_all(client, world, session, [("report.pdf", payload)])

    barrier = threading.Barrier(2)

    def complete(comment: str):
        barrier.wait(timeout=5)
        return client.post(
            f"/submissions/resumable/{session['uploadId']}/complete",
            headers=_auth(world.student_token),
            json={"comment": comment},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(complete, ["并发甲", "并发乙"]))
    assert all(response.status_code in {200, 202} for response in responses), [
        (response.status_code, response.text) for response in responses
    ]
    # 若一个请求看到 committing，再次幂等查询/完成应得到同一回执。
    final = client.post(
        f"/submissions/resumable/{session['uploadId']}/complete",
        headers=_auth(world.student_token),
        json={"comment": "并发甲"},
    )
    assert final.status_code == 200, final.text
    with harness["factory"]() as db:
        repo = Repository(db)
        submissions = repo.list_submissions(student_id=world.student_id)
        assert len(submissions) == 1
        assert submissions[0].comment in {"并发甲", "并发乙"}
    assert len(email.messages) == 1


def test_multipart_operation_id_deduplicates_retry(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    world: World = harness["world"]
    email: RecordingEmail = harness["email"]
    for _ in range(2):
        response = client.post(
            f"/assignments/{world.assignment_id}/submissions",
            headers=_auth(world.student_token),
            files=[("files", ("quick.pdf", b"quick", "application/pdf"))],
            data={"comment": "幂等快速提交", "operationId": "quick-op-1"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["operationId"] == "quick-op-1"
    assert len(email.messages) == 1
    with harness["factory"]() as db:
        repo = Repository(db)
        submissions = repo.list_submissions(student_id=world.student_id)
        assert len(submissions) == 1
        assert submissions[0].comment == "幂等快速提交"
