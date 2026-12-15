"""提交导出服务：课程/作业共用临时 ZIP、CSV 安全文本和可对账清单。"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import tempfile
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterable, Sequence

from app.adapters.storage_service import StorageService
from app.core.clock import now_cn_naive
from app.core.errors import ErrorCode
from app.models import Assignment, Class, Course, Submission, User
from app.repository import Repository
from app.services.transfer_service import TransferLimits

__all__ = [
    "ExportArtifact",
    "ExportBuildCancelled",
    "ExportBuildError",
    "SubmissionExportService",
    "csv_safe_text",
]

logger = logging.getLogger(__name__)


def csv_safe_text(value: object) -> str:
    """把用户可控文本转换为 Excel 不易执行公式的单元格文本。

    CSV 采取标准引号转义；另外对以 ``= + - @`` 或制表/换行开头的文本前置单引号。
    保留原始换行与逗号，使 Excel 仍可正确识别列和单元格。
    """
    text = "" if value is None else str(value)
    text = text.replace("\x00", "")
    candidate = text.lstrip(" ")
    if candidate.startswith(("=", "+", "-", "@", "\t", "\r", "\n")):
        return "'" + text
    return text


def _safe_segment(value: object, fallback: str = "_") -> str:
    text = str(value or "").strip().replace("\\", "_").replace("/", "_")
    for bad in ("\x00", ":", "*", "?", '"', "<", ">", "|", "\n", "\r", "\t"):
        text = text.replace(bad, "_")
    text = text.strip(". ")
    return text or fallback


def _unique_member(parts: Sequence[str], used: set[str]) -> str:
    """在 ZIP 全局路径集合中稳定消歧。"""
    clean = [_safe_segment(part, "item") for part in parts]
    candidate = "/".join(clean)
    stem, ext = os.path.splitext(candidate)
    counter = 2
    while candidate.casefold() in used:
        candidate = f"{stem}({counter}){ext}"
        counter += 1
    used.add(candidate.casefold())
    return candidate


@dataclass(frozen=True)
class ExportArtifact:
    path: str
    filename: str
    media_type: str = "application/zip"
    missing: tuple[dict[str, Any], ...] = ()


class ExportBuildCancelled(Exception):
    """任务在生成过程中收到取消或失去租约。"""


class ExportBuildError(Exception):
    def __init__(self, error_code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message


class SubmissionExportService:
    """同步构建 ZIP；路由以同步函数运行，因而不会阻塞事件循环。"""

    def __init__(
        self,
        limits: TransferLimits,
        *,
        checkpoint: Callable[[], bool] | None = None,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> None:
        self.limits = limits
        self._deadline = time.monotonic() + limits.export_timeout_seconds
        self._checkpoint = checkpoint
        self._progress_callback = progress_callback
        self._missing: list[dict[str, Any]] = []

    def _check_deadline(self) -> None:
        if time.monotonic() > self._deadline:
            raise ExportBuildError(ErrorCode.STORAGE_TIMEOUT, "导出超时，请稍后重试")
        if self._checkpoint is not None and not self._checkpoint():
            raise ExportBuildCancelled("导出任务已取消或租约已失效")

    def _progress(self, completed: int, total: int) -> None:
        if self._progress_callback is not None:
            self._progress_callback(completed, total)

    def _new_archive(self) -> tuple[str, BinaryIO]:
        directory = self.limits.export_temp_dir
        if directory:
            Path(directory).mkdir(parents=True, exist_ok=True)
        fd, path = tempfile.mkstemp(
            prefix="submission-export-",
            suffix=".zip",
            dir=directory,
        )
        return path, os.fdopen(fd, "w+b")

    @staticmethod
    def _open_stream(storage: StorageService, storage_id: str) -> BinaryIO | None:
        opener = getattr(storage, "open_stream", None)
        if callable(opener):
            try:
                return opener(storage_id)
            except Exception:
                return None
        loader = getattr(storage, "load", None)
        if not callable(loader):
            return None
        try:
            data = loader(storage_id)
        except Exception:
            return None
        return io.BytesIO(data) if data is not None else None

    def _write_streamed_member(
        self,
        zf: zipfile.ZipFile,
        member: str,
        stream: BinaryIO,
        *,
        raw_bytes_used: int,
    ) -> tuple[int, str, int]:
        digest = hashlib.sha256()
        size = 0
        try:
            with zf.open(member, "w") as target:
                while True:
                    self._check_deadline()
                    chunk = stream.read(self.limits.export_chunk_size)
                    if not chunk:
                        break
                    size += len(chunk)
                    if raw_bytes_used + size > self.limits.export_max_bytes:
                        raise ExportBuildError(
                            ErrorCode.FILE_TOO_LARGE,
                            "导出内容超过临时文件配额",
                        )
                    digest.update(chunk)
                    target.write(chunk)
        finally:
            try:
                stream.close()
            except Exception:
                pass
        return size, digest.hexdigest(), raw_bytes_used + size

    @staticmethod
    def _json_bytes(value: object) -> bytes:
        return json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")

    @staticmethod
    def _append_manifest_entry(
        manifest: dict[str, Any],
        path: str,
        size: int,
        sha256: str,
        **extra: Any,
    ) -> None:
        entry = {"path": path, "bytes": size, "sha256": sha256}
        entry.update(extra)
        manifest["files"].append(entry)

    def build_course(
        self,
        repository: Repository,
        storage: StorageService,
        course: Course,
    ) -> ExportArtifact:
        assignments = repository.list_assignments(course_id=course.id)
        students = repository.list_students(class_id=course.class_id)
        students_by_id = {student.id: student for student in students}
        submissions = repository.list_submissions(course_id=course.id)
        submissions_by_assignment: dict[str, list[Submission]] = {}
        for submission in submissions:
            submissions_by_assignment.setdefault(submission.assignment_id, []).append(submission)
        published_archives = repository.list_published_archives_for_course(course.id)
        archived_assignment_ids = {
            archive.assignment_id for archive in published_archives
        }
        export_cutoff = now_cn_naive()
        archived_items = [
            {
                "assignmentId": archive.assignment_id,
                "assignmentTitle": archive.assignment_title,
                "archiveId": archive.id,
                "status": archive.status,
                "archivedAt": (
                    archive.archived_at.isoformat(timespec="seconds")
                    if archive.archived_at is not None
                    else None
                ),
                "teacherExpiresAt": (
                    archive.teacher_expires_at.isoformat(timespec="seconds")
                    if archive.teacher_expires_at is not None
                    else None
                ),
                "archiveApi": f"/api/assignments/{archive.assignment_id}/archive",
            }
            for archive in published_archives
        ]

        root = _safe_segment(course.name, "课程")
        csv_rows: list[list[object]] = []
        index = {(sub.student_id, sub.assignment_id): sub for sub in submissions}
        for assignment in assignments:
            for student in students:
                self._check_deadline()
                csv_rows.append(
                    self._status_row(
                        assignment,
                        student,
                        index.get((student.id, assignment.id)),
                        include_assignment_title=True,
                    )
                )

        def attachment_steps() -> Iterable[tuple[Assignment, Submission, dict[str, Any]]]:
            for assignment in assignments:
                if (
                    assignment.id in archived_assignment_ids
                    or assignment.deadline <= export_cutoff
                ):
                    continue
                for submission in submissions_by_assignment.get(assignment.id, []):
                    for meta in submission.files or []:
                        yield assignment, submission, meta

        return self._build(
            storage=storage,
            root=root,
            scope={"type": "course", "id": course.id, "name": course.name},
            csv_headers=[
                "作业标题",
                "学号",
                "姓名",
                "提交状态",
                "提交时间",
                "是否迟交",
                "文件",
                "备注",
            ],
            csv_rows=csv_rows,
            assignment_steps=attachment_steps(),
            students_by_id=students_by_id,
            standalone_assignment=None,
            archived_items=archived_items,
        )

    def build_assignment(
        self,
        repository: Repository,
        storage: StorageService,
        assignment: Assignment,
        course: Course,
        clazz: Class | None,
    ) -> ExportArtifact:
        if (
            repository.published_archive_for_assignment(assignment.id) is not None
            or assignment.deadline <= now_cn_naive()
        ):
            raise ExportBuildError(
                ErrorCode.FORBIDDEN,
                "作业已截止或已归档，旧附件导出入口已关闭，请下载正式归档包",
            )
        students = (
            repository.list_students(class_id=clazz.id)
            if clazz is not None
            else []
        )
        students_by_id = {student.id: student for student in students}
        submissions = repository.list_submissions(assignment_id=assignment.id)
        roster = list(students)
        roster_ids = {student.id for student in roster}
        for submission in submissions:
            if submission.student_id not in roster_ids:
                extra = repository.get_user(submission.student_id)
                if extra is not None:
                    roster.append(extra)
                    students_by_id[extra.id] = extra
                    roster_ids.add(extra.id)

        index = {sub.student_id: sub for sub in submissions}
        csv_rows: list[list[object]] = []
        for student in roster:
            self._check_deadline()
            csv_rows.append(self._status_row(assignment, student, index.get(student.id)))

        def attachment_steps() -> Iterable[tuple[Assignment, Submission, dict[str, Any]]]:
            for submission in submissions:
                for meta in submission.files or []:
                    yield assignment, submission, meta

        return self._build(
            storage=storage,
            root=_safe_segment(assignment.title, "作业"),
            scope={"type": "assignment", "id": assignment.id, "name": assignment.title},
            csv_headers=[
                "学号",
                "姓名",
                "提交状态",
                "提交时间",
                "是否迟交",
                "文件",
                "备注",
            ],
            csv_rows=csv_rows,
            assignment_steps=attachment_steps(),
            students_by_id=students_by_id,
            standalone_assignment=assignment,
        )

    def build_course_status(
        self,
        repository: Repository,
        course: Course,
    ) -> ExportArtifact:
        """只生成课程提交状态表，不读取任何附件。"""
        assignments = repository.list_assignments(course_id=course.id)
        students = repository.list_students(class_id=course.class_id)
        submissions = repository.list_submissions(course_id=course.id)
        index = {(sub.student_id, sub.assignment_id): sub for sub in submissions}
        rows: list[list[object]] = []
        for assignment in assignments:
            for student in students:
                self._check_deadline()
                rows.append(
                    self._status_row(
                        assignment,
                        student,
                        index.get((student.id, assignment.id)),
                        include_assignment_title=True,
                    )
                )
        return self._build_csv(
            rows,
            headers=[
                "作业标题", "学号", "姓名", "提交状态", "提交时间", "是否迟交", "文件", "备注"
            ],
            filename=f"{_safe_segment(course.name, '课程')}_提交状态表.csv",
        )

    def build_assignment_status(
        self,
        repository: Repository,
        assignment: Assignment,
        clazz: Class | None,
    ) -> ExportArtifact:
        """只生成作业提交状态表，不读取任何附件。"""
        students = repository.list_students(class_id=clazz.id) if clazz is not None else []
        submissions = repository.list_submissions(assignment_id=assignment.id)
        roster = list(students)
        roster_ids = {student.id for student in roster}
        for submission in submissions:
            if submission.student_id not in roster_ids:
                extra = repository.get_user(submission.student_id)
                if extra is not None:
                    roster.append(extra)
                    roster_ids.add(extra.id)
        index = {sub.student_id: sub for sub in submissions}
        rows: list[list[object]] = []
        for student in roster:
            self._check_deadline()
            rows.append(self._status_row(assignment, student, index.get(student.id)))
        return self._build_csv(
            rows,
            headers=["学号", "姓名", "提交状态", "提交时间", "是否迟交", "文件", "备注"],
            filename=f"{_safe_segment(assignment.title, '作业')}_提交状态表.csv",
        )

    def _build_csv(
        self,
        rows: Sequence[Sequence[object]],
        *,
        headers: Sequence[str],
        filename: str,
    ) -> ExportArtifact:
        directory = self.limits.export_temp_dir
        if directory:
            Path(directory).mkdir(parents=True, exist_ok=True)
        fd, path = tempfile.mkstemp(prefix="submission-status-", suffix=".csv", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as output:
                writer = csv.writer(output, lineterminator="\r\n")
                writer.writerow([csv_safe_text(value) for value in headers])
                for row in rows:
                    self._check_deadline()
                    writer.writerow([csv_safe_text(value) for value in row])
                    if output.tell() > self.limits.export_max_bytes:
                        raise ExportBuildError(
                            ErrorCode.FILE_TOO_LARGE,
                            "导出内容超过临时文件配额",
                        )
            if os.path.getsize(path) > self.limits.export_max_bytes:
                raise ExportBuildError(ErrorCode.FILE_TOO_LARGE, "导出内容超过临时文件配额")
            self._progress(len(rows), len(rows))
            return ExportArtifact(
                path=path,
                filename=filename,
                media_type="text/csv; charset=utf-8",
            )
        except BaseException:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            raise

    def _status_row(
        self,
        assignment: Assignment,
        student: User,
        submission: Submission | None,
        *,
        include_assignment_title: bool = False,
    ) -> list[object]:
        student_id = student.student_id or student.account
        if submission is None:
            row = [
                csv_safe_text(student_id),
                csv_safe_text(student.name or ""),
                "未提交",
                "",
                "",
                "",
                "",
            ]
            if include_assignment_title:
                row.insert(0, csv_safe_text(assignment.title))
            return row
        submitted_at = submission.submitted_at
        is_late = (
            submitted_at is not None
            and assignment.deadline is not None
            and submitted_at > assignment.deadline
        )
        file_names = "; ".join(str(meta.get("name", "")) for meta in (submission.files or []))
        row = [
            csv_safe_text(student_id),
            csv_safe_text(student.name or ""),
            "已提交",
            submitted_at.strftime("%Y-%m-%d %H:%M:%S") if submitted_at else "",
            "是" if is_late else "否",
            csv_safe_text(file_names),
            csv_safe_text(submission.comment or ""),
        ]
        if include_assignment_title:
            row.insert(0, csv_safe_text(assignment.title))
        return row

    def _record_missing(self, item: dict[str, Any], completed: int, total: int) -> None:
        self._missing.append(item)
        self._progress(completed, total)

    def _build(
        self,
        *,
        storage: StorageService,
        root: str,
        scope: dict[str, Any],
        csv_headers: Sequence[str],
        csv_rows: Sequence[Sequence[object]],
        assignment_steps: Iterable[tuple[Assignment, Submission, dict[str, Any]]],
        students_by_id: dict[str, User],
        standalone_assignment: Assignment | None,
        archived_items: Sequence[dict[str, Any]] = (),
    ) -> ExportArtifact:
        archive_path, archive_file = self._new_archive()
        self._missing = []
        steps = list(assignment_steps)
        total_files = len(steps)
        completed_files = 0
        self._progress(0, total_files)
        used_paths: set[str] = set()
        manifest: dict[str, Any] = {
            "format": "homework-submission-export-v1",
            "scope": scope,
            "generatedAt": datetime.now(timezone.utc).isoformat(),
            "files": [],
        }
        missing = self._missing
        raw_bytes = 0
        try:
            with archive_file:
                with zipfile.ZipFile(
                    archive_file,
                    mode="w",
                    compression=zipfile.ZIP_DEFLATED,
                    compresslevel=6,
                    allowZip64=True,
                ) as zf:
                    csv_buffer = io.StringIO()
                    writer = csv.writer(csv_buffer, lineterminator="\r\n")
                    writer.writerow([csv_safe_text(value) for value in csv_headers])
                    for row in csv_rows:
                        self._check_deadline()
                        writer.writerow([csv_safe_text(value) for value in row])
                    csv_bytes = ("\ufeff" + csv_buffer.getvalue()).encode("utf-8")
                    csv_path = _unique_member([root, "提交状态表.csv"], used_paths)
                    zf.writestr(csv_path, csv_bytes)
                    self._append_manifest_entry(
                        manifest,
                        csv_path,
                        len(csv_bytes),
                        hashlib.sha256(csv_bytes).hexdigest(),
                        kind="status_csv",
                    )

                    assignment_folders: dict[str, str] = {}
                    student_folders: dict[tuple[str, str], str] = {}
                    for assignment, submission, meta in steps:
                        self._check_deadline()
                        if standalone_assignment is None:
                            assignment_folder = assignment_folders.get(assignment.id)
                            if assignment_folder is None:
                                assignment_folder = _unique_member(
                                    [root, _safe_segment(assignment.title, "作业")],
                                    used_paths,
                                ).rsplit("/", 1)[-1]
                                assignment_folders[assignment.id] = assignment_folder
                            parent = [root, assignment_folder]
                        else:
                            parent = [root]

                        student = students_by_id.get(submission.student_id)
                        label = (
                            (student.student_id or student.account)
                            if student is not None
                            else submission.student_id
                        )
                        if student is not None and student.name:
                            label = f"{label}_{student.name}"
                        folder_key = (assignment.id, submission.student_id)
                        student_folder = student_folders.get(folder_key)
                        if student_folder is None:
                            student_folder = _unique_member(
                                [*parent, _safe_segment(label, "学生")],
                                used_paths,
                            ).rsplit("/", 1)[-1]
                            student_folders[folder_key] = student_folder
                        file_parent = [*parent, student_folder]
                        original_name = _safe_segment(meta.get("name"), "file")
                        member = _unique_member([*file_parent, original_name], used_paths)

                        storage_id = meta.get("storageId")
                        if not storage_id:
                            self._record_missing(
                                {
                                    "assignment": assignment.title,
                                    "studentId": label,
                                    "file": original_name,
                                    "archivePath": member,
                                    "reason": "记录缺少 storageId",
                                },
                                completed_files + 1,
                                total_files,
                            )
                            completed_files += 1
                            continue
                        stream = self._open_stream(storage, str(storage_id))
                        if stream is None:
                            self._record_missing(
                                {
                                    "assignment": assignment.title,
                                    "studentId": label,
                                    "file": original_name,
                                    "archivePath": member,
                                    "storageId": str(storage_id),
                                    "reason": "存储对象不存在或无法读取",
                                },
                                completed_files + 1,
                                total_files,
                            )
                            completed_files += 1
                            continue
                        try:
                            size, digest, raw_bytes = self._write_streamed_member(
                                zf,
                                member,
                                stream,
                                raw_bytes_used=raw_bytes,
                            )
                        except (ExportBuildError, ExportBuildCancelled):
                            raise
                        except Exception as exc:
                            raise ExportBuildError(
                                ErrorCode.STORAGE_FAILED,
                                "读取附件时发生存储错误，导出已取消",
                            ) from exc

                        expected = meta.get("size")
                        expected_size = expected if isinstance(expected, int) else None
                        self._append_manifest_entry(
                            manifest,
                            member,
                            size,
                            digest,
                            assignmentId=assignment.id,
                            studentId=submission.student_id,
                            originalName=original_name,
                            expectedBytes=expected_size,
                            sizeMismatch=(
                                expected_size is not None and expected_size != size
                            ),
                        )
                        completed_files += 1
                        self._progress(completed_files, total_files)
                        if expected_size is not None and expected_size != size:
                            self._record_missing(
                                {
                                    "assignment": assignment.title,
                                    "studentId": label,
                                    "file": original_name,
                                    "archivePath": member,
                                    "storageId": str(storage_id),
                                    "reason": "读取字节数与提交记录不一致",
                                    "expectedBytes": expected_size,
                                    "actualBytes": size,
                                },
                                completed_files,
                                total_files,
                            )
                        if archive_file.tell() > self.limits.export_max_bytes:
                            raise ExportBuildError(
                                ErrorCode.FILE_TOO_LARGE,
                                "导出 ZIP 超过临时文件配额",
                            )

                    missing_path = _unique_member([root, "缺失清单.json"], used_paths)
                    missing_bytes = self._json_bytes(
                        {"count": len(missing), "items": missing}
                    )
                    zf.writestr(missing_path, missing_bytes)
                    self._append_manifest_entry(
                        manifest,
                        missing_path,
                        len(missing_bytes),
                        hashlib.sha256(missing_bytes).hexdigest(),
                        kind="missing_manifest",
                    )

                    if archived_items:
                        archived_path = _unique_member(
                            [root, "已归档作业.json"], used_paths
                        )
                        archived_bytes = self._json_bytes(
                            {
                                "count": len(archived_items),
                                "items": list(archived_items),
                            }
                        )
                        zf.writestr(archived_path, archived_bytes)
                        self._append_manifest_entry(
                            manifest,
                            archived_path,
                            len(archived_bytes),
                            hashlib.sha256(archived_bytes).hexdigest(),
                            kind="archived_assignments",
                        )

                    manifest_path = _unique_member([root, "manifest.json"], used_paths)
                    zf.writestr(manifest_path, self._json_bytes(manifest))

            if os.path.getsize(archive_path) > self.limits.export_max_bytes:
                raise ExportBuildError(ErrorCode.FILE_TOO_LARGE, "导出 ZIP 超过临时文件配额")
            filename = f"{scope['name']}_提交汇总.zip"
            self._progress(total_files, total_files)
            return ExportArtifact(
                path=archive_path,
                filename=filename,
                missing=tuple(self._missing),
            )
        except BaseException:
            try:
                archive_file.close()
            except Exception:
                pass
            try:
                os.remove(archive_path)
            except FileNotFoundError:
                pass
            raise


def remove_export_artifact(path: str) -> None:
    """响应完成后删除临时 ZIP；清理失败只记录，不影响已发送内容。"""
    try:
        os.remove(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.warning("临时导出文件清理失败：path=%s reason=%s", path, type(exc).__name__)
