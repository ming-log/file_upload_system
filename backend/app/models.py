"""ORM 数据模型（SQLAlchemy 2.x 声明式映射）。

为对接前端（Figma 重写版）的数据形态，本模块在原有五张核心表的基础上做了如下调整：

* 角色（``User.role``）统一使用小写：``admin`` / ``teacher`` / ``student``，与前端
  ``Role`` 类型保持一致。
* 各实体补充 ``created_at`` 创建时间；``Class`` 增加可选 ``logo``（base64 data URL），
  ``Course`` 增加 ``teacher_id``（课程创建者）。
* ``Assignment.allowed_extensions`` 直接存储前端的文件类型 token（如 ``.pdf`` / ``*``），
  ``max_file_size_mb`` 放宽上限（前端滑块最大 500MB）。
* ``Submission`` 支持「一次提交多个文件 + 备注」：``files`` 以 JSON 列表存储每个文件的
  ``{name, size, type, storageId}``，并新增 ``comment`` 字段；同一学生对同一作业仅保留
  一条提交记录（重新提交即覆盖）。

字段长度上限以业务约束为准，``String(N)`` 仅作为持久化层的存储宽度提示。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import JSON

from app.core.clock import now_cn_naive
from app.db import Base

__all__ = [
    "User",
    "Class",
    "Course",
    "Assignment",
    "Submission",
    "SubmissionDownloadToken",
    "AssignmentArchive",
    "ArchiveCleanupItem",
    "ArchiveDownloadToken",
    "ArchiveWorkerState",
]


class User(Base):
    """统一用户模型：admin、teacher、student 共用一张表，通过 ``role`` 区分。

    登录标识约定：
    * admin / teacher 通过全局唯一的 ``account`` 登录；
    * student 通过「所在学校 + 学号」登录（学号 ``student_id`` 仅在同一学校内唯一，
      不同学校可重复），学校取自其班级 :attr:`Class.school`。

    因此不再设置 ``account`` / ``student_id`` 的全局唯一约束，唯一性改由应用层
    按角色与学校上下文校验（见 repository 与各路由校验）。
    """

    __tablename__ = "users"
    __table_args__ = (
        Index("ix_users_class_role", "class_id", "role"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    # role ∈ {admin, teacher, student}（小写，与前端一致）。
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    # account：admin/teacher 的全局唯一登录标识；student 存其学号（不参与登录）。
    account: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    email: Mapped[Optional[str]] = mapped_column(String(254), nullable=True)
    password: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # avatar：用户头像（base64 data URL），可选。
    avatar: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # email_verified：学生是否已完成邮箱验证（首次登录强制验证并改密）。
    email_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_cn_naive)

    # ---- Student 特有字段（其它角色为空） ----
    student_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    class_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("classes.id"), nullable=True
    )

    # ---- 关系 ----
    enrolled_class: Mapped[Optional["Class"]] = relationship(
        "Class", back_populates="students", foreign_keys=[class_id]
    )
    classes_taught: Mapped[list["Class"]] = relationship(
        "Class", back_populates="teacher", foreign_keys="Class.teacher_id"
    )
    submissions: Mapped[list["Submission"]] = relationship(
        "Submission", back_populates="student"
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<User id={self.id!r} role={self.role!r} account={self.account!r}>"


class Class(Base):
    """班级：学校 / 年级 / 专业，记录创建教师，可选班级 LOGO。"""

    __tablename__ = "classes"
    __table_args__ = (
        Index("ix_classes_teacher_id", "teacher_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    school: Mapped[str] = mapped_column(String(50), nullable=False)
    grade: Mapped[str] = mapped_column(String(50), nullable=False)
    major: Mapped[str] = mapped_column(String(50), nullable=False)
    # logo：可选，前端以 base64 data URL 形式上传，存储为长文本。
    logo: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    teacher_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_cn_naive)

    # ---- 关系 ----
    teacher: Mapped["User"] = relationship(
        "User", back_populates="classes_taught", foreign_keys=[teacher_id]
    )
    students: Mapped[list["User"]] = relationship(
        "User", back_populates="enrolled_class", foreign_keys="User.class_id"
    )
    courses: Mapped[list["Course"]] = relationship("Course", back_populates="enrolled_class")

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<Class id={self.id!r} school={self.school!r} major={self.major!r}>"


class Course(Base):
    """课程：学期 + 课程名称，关联班级与创建教师。"""

    __tablename__ = "courses"
    __table_args__ = (
        Index("ix_courses_teacher_class", "teacher_id", "class_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    semester: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(50), nullable=False)
    class_id: Mapped[str] = mapped_column(String(36), ForeignKey("classes.id"), nullable=False)
    teacher_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_cn_naive)

    # ---- 关系 ----
    enrolled_class: Mapped["Class"] = relationship("Class", back_populates="courses")
    assignments: Mapped[list["Assignment"]] = relationship(
        "Assignment", back_populates="course"
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<Course id={self.id!r} name={self.name!r} semester={self.semester!r}>"


class Assignment(Base):
    """作业：标题 / 说明 / 关联课程 / 提交约束（扩展名、大小、截止时间）。"""

    __tablename__ = "assignments"
    __table_args__ = (
        Index("ix_assignments_course_deadline", "course_id", "deadline"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    title: Mapped[str] = mapped_column(String(100), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    course_id: Mapped[str] = mapped_column(String(36), ForeignKey("courses.id"), nullable=False)
    # allowed_extensions：前端文件类型 token 列表（如 ".pdf" / ".zip" / "*"）。
    allowed_extensions: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    max_file_size_mb: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    deadline: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_cn_naive)

    # ---- 关系 ----
    course: Mapped["Course"] = relationship("Course", back_populates="assignments")
    submissions: Mapped[list["Submission"]] = relationship(
        "Submission", back_populates="assignment"
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<Assignment id={self.id!r} title={self.title!r} course_id={self.course_id!r}>"


class SubmissionDownloadToken(Base):
    """一次性、短时的单个作业附件下载凭据。

    只保存随机凭据的 SHA-256 摘要，不保存原始 URL/token。``auth_snapshot`` 绑定签发
    用户、服务端会话以及签发时的当前凭据指纹，兑换时必须重新计算并恒时比较。
    """

    __tablename__ = "submission_download_tokens"
    __table_args__ = (
        Index("ix_submission_download_tokens_expires_at", "expires_at"),
    )

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    session_id: Mapped[str] = mapped_column(String(64), nullable=False)
    auth_snapshot: Mapped[str] = mapped_column(String(64), nullable=False)
    submission_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("submissions.id", ondelete="CASCADE"), nullable=False
    )
    storage_id: Mapped[str] = mapped_column(String(1024), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class AssignmentArchive(Base):
    """作业截止后生成的正式归档包。

    一个作业最多保留一条归档记录；即使管理员已经彻底删除归档包，该行仍作为墓碑
    保留，``status='deleted'`` 且 ``deleted_at``/``deleted_by`` 可审计。只要
    ``archived_at`` 非空，就表示该归档曾完整发布；构建中的候选包只记录在
    ``candidate_storage_id``，下载与清理只能使用 ``storage_id``。
    """

    __tablename__ = "assignment_archives"
    __table_args__ = (
        UniqueConstraint(
            "assignment_id", name="uq_assignment_archives_assignment_id"
        ),
        Index("ix_assignment_archives_status_lease", "status", "lease_expires_at"),
        Index(
            "ix_assignment_archives_cleanup",
            "status",
            "cleanup_status",
            "cleanup_next_attempt_at",
        ),
        Index(
            "ix_assignment_archives_reminder",
            "status",
            "teacher_expires_at",
            "reminder_sent_at",
        ),
        Index("ix_assignment_archives_deletion", "status", "deletion_lease_expires_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    assignment_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("assignments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    course_id: Mapped[str] = mapped_column(String(36), nullable=False)
    teacher_id: Mapped[str] = mapped_column(String(36), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    progress: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    assignment_title: Mapped[str] = mapped_column(String(100), nullable=False)
    course_name: Mapped[str] = mapped_column(String(50), nullable=False)
    teacher_name: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_id: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    filename: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    archive_size: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    original_size: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    file_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    archived_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    teacher_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True
    )
    cleanup_status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending"
    )
    reminder_sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    deleted_by: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    snapshot_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=now_cn_naive
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=now_cn_naive, onupdate=now_cn_naive
    )

    # ---- 后台打包领取、心跳与崩溃恢复 ----
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    attempt_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    candidate_storage_id: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    manifest_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    snapshot_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    worker_id: Mapped[Optional[str]] = mapped_column(String(160), nullable=True)
    claim_token: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    heartbeat_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # ---- 逐文件清理（真实进度与共享引用跳过原因） ----
    cleanup_total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cleanup_done: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cleanup_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    cleanup_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    cleanup_completed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True
    )
    cleanup_worker_id: Mapped[Optional[str]] = mapped_column(String(160), nullable=True)
    cleanup_claim_token: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    cleanup_lease_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True
    )
    cleanup_next_attempt_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True
    )
    cleanup_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # ---- T+144h 提醒去重与退避 ----
    reminder_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reminder_next_attempt_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True
    )
    reminder_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    reminder_teacher_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    reminder_claim_token: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    reminder_lease_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True
    )
    admin_notified_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # ---- 管理员彻底删除领取与审计 ----
    deletion_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    deletion_worker_id: Mapped[Optional[str]] = mapped_column(String(160), nullable=True)
    deletion_claim_token: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    deletion_lease_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True
    )
    deletion_next_attempt_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True
    )
    deletion_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    deleted_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    released_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    delete_summary_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class ArchiveCleanupItem(Base):
    """归档发布后待清理的一个原始存储对象。"""

    __tablename__ = "archive_cleanup_items"
    __table_args__ = (
        UniqueConstraint(
            "archive_id", "storage_id", name="uq_archive_cleanup_archive_storage"
        ),
        Index(
            "ix_archive_cleanup_status_next",
            "archive_id",
            "status",
            "next_attempt_at",
        ),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    archive_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("assignment_archives.id", ondelete="CASCADE"),
        nullable=False,
    )
    storage_id: Mapped[str] = mapped_column(String(1024), nullable=False)
    filename: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    expected_size: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    skip_reason: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=now_cn_naive
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=now_cn_naive, onupdate=now_cn_naive
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class ArchiveDownloadToken(Base):
    """归档 ZIP 的一次性短时下载凭据与在途流租约。"""

    __tablename__ = "archive_download_tokens"
    __table_args__ = (
        Index("ix_archive_download_tokens_archive", "archive_id"),
        Index("ix_archive_download_tokens_expires", "expires_at"),
        Index("ix_archive_download_tokens_lease", "lease_expires_at"),
    )

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    archive_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("assignment_archives.id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    session_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # B 在开始流式响应时写入 started_at 与 lease_expires_at；响应结束写 completed_at。
    # 删除 worker 只等待仍有未完成流租约的已使用凭据。
    auth_snapshot: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class ArchiveWorkerState(Base):
    """归档自动扫描的首次启用时间与全局单打包租约。"""

    __tablename__ = "assignment_archive_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    first_enabled_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_scan_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    builder_owner: Mapped[Optional[str]] = mapped_column(String(160), nullable=True)
    builder_lease_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=now_cn_naive
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=now_cn_naive, onupdate=now_cn_naive
    )


class Submission(Base):
    """作业提交记录：关联学生与作业，支持多文件 + 备注。"""

    __tablename__ = "submissions"
    __table_args__ = (
        # 同一学生对同一作业仅保留一条记录（重新提交覆盖）。
        UniqueConstraint("student_id", "assignment_id", name="uq_submissions_student_assignment"),
        Index("ix_submissions_assignment_student", "assignment_id", "student_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    student_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    assignment_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("assignments.id"), nullable=False
    )
    # files：JSON 列表，每项形如 {"name", "size", "type", "storageId"}。
    files: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    comment: Mapped[str] = mapped_column(Text, nullable=False, default="")
    submitted_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    # ---- 关系 ----
    student: Mapped["User"] = relationship(
        "User", back_populates="submissions", foreign_keys=[student_id]
    )
    assignment: Mapped["Assignment"] = relationship("Assignment", back_populates="submissions")

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"<Submission id={self.id!r} student_id={self.student_id!r} "
            f"assignment_id={self.assignment_id!r}>"
        )


# Register extension tables in ``Base.metadata``.  They remain optional for
# pre-migration databases because the core ORM models never join to them.
from app.db_constraints import StaffAccountKey, StudentSchoolKey  # noqa: E402,F401
