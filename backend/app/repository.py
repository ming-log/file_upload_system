"""Repository 层：封装数据库访问（全量 CRUD）。

为对接前端（Figma 重写版）的增删改查需求，本层在原有「创建 + 查重 + 事务」的基础上
扩展为对五张核心表的完整 CRUD 能力：列表、按主键读取、创建、更新、删除，以及级联
删除（删除班级/课程/作业时一并清理其下属记录，避免孤立数据）。

设计要点：

* 构造时接收一个 :class:`~sqlalchemy.orm.Session`（由 :mod:`app.db` 会话工厂创建），
  生产与测试均可注入。
* 写操作统一通过 :meth:`Repository.transaction` 上下文管理器保证原子性。
* 主键统一使用 ``uuid4().hex``；调用方未显式提供时自动生成。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.clock import now_cn_naive
from app.db_constraints import (
    StaffAccountKey,
    StudentSchoolKey,
    identity_tables_available,
    normalize_account,
    normalize_school_key,
    raise_if_constraint_conflict,
)
from app.models import (
    Assignment,
    AssignmentArchive,
    Class,
    Course,
    Submission,
    User,
)

__all__ = ["Repository", "new_id"]


def new_id() -> str:
    """生成 32 位十六进制主键标识。"""
    return uuid.uuid4().hex


class Repository:
    """封装五张核心表的数据库访问、查询与事务边界。"""

    def __init__(self, session: Session) -> None:
        self._session = session
        # Detect extension tables before the first request transaction starts.
        # Inspecting an active SQLite StaticPool transaction would share and
        # roll back the request connection, so this must not be lazy.
        bind = session.get_bind()
        self._identity_tables_available = identity_tables_available(bind)

    @property
    def session(self) -> Session:
        return self._session

    # ------------------------------------------------------------------ #
    # 事务边界                                                            #
    # ------------------------------------------------------------------ #

    @contextmanager
    def transaction(self) -> Iterator["Repository"]:
        """事务上下文：正常退出提交，异常回滚并重新抛出。"""
        try:
            yield self
            self._session.commit()
        except Exception:
            self._session.rollback()
            raise

    def commit(self) -> None:
        self._session.commit()

    def flush(self) -> None:
        self._session.flush()

    # ------------------------------------------------------------------ #
    # Identity-key extension tables                                      #
    # ------------------------------------------------------------------ #

    def identity_tables_available(self) -> bool:
        """Return whether the explicit identity-key migration has run.

        Unmigrated databases remain fully usable: application-level checks are
        still performed, while the atomic database guard becomes available as
        soon as the operator runs the explicit migration.
        """

        return bool(self._identity_tables_available)

    def _sync_identity_key(
        self, user: User, *, school: Optional[str] = None, flush: bool = True
    ) -> None:
        """Create/update/remove the user's extension key in the current session.

        The caller controls the transaction boundary.  ``IntegrityError`` from
        the extension tables is translated to a stable business conflict so API
        routes can return 409 rather than leaking database details.
        """

        if not self.identity_tables_available():
            return

        staff_key = self._session.get(StaffAccountKey, user.id)
        student_key = self._session.get(StudentSchoolKey, user.id)

        if user.role in {"admin", "teacher"}:
            account = normalize_account(user.account)
            if staff_key is None:
                self._session.add(
                    StaffAccountKey(user_id=user.id, account=account)
                )
            elif staff_key.account != account:
                staff_key.account = account
            if student_key is not None:
                self._session.delete(student_key)
        elif user.role == "student" and user.student_id and user.class_id:
            if school is None:
                clazz = self._session.get(Class, user.class_id)
                school = clazz.school if clazz is not None else None
            if school is not None:
                key = normalize_school_key(school)
                if student_key is None:
                    self._session.add(
                        StudentSchoolKey(
                            user_id=user.id,
                            school_key=key,
                            student_id=user.student_id,
                        )
                    )
                else:
                    student_key.school_key = key
                    student_key.student_id = user.student_id
            if staff_key is not None:
                self._session.delete(staff_key)
        else:
            if staff_key is not None:
                self._session.delete(staff_key)
            if student_key is not None:
                self._session.delete(student_key)

        if flush:
            try:
                self._session.flush()
            except IntegrityError as error:
                raise_if_constraint_conflict(error)
                raise

    # ------------------------------------------------------------------ #
    # 唯一性 / 存在性                                                     #
    # ------------------------------------------------------------------ #

    def account_exists(self, account: str, *, exclude_id: Optional[str] = None) -> bool:
        """教职工登录账号是否已存在（仅比较 admin / teacher）。"""
        stmt = select(User.id).where(
            User.account == account,
            User.role.in_(("admin", "teacher")),
        )
        if exclude_id is not None:
            stmt = stmt.where(User.id != exclude_id)
        return self._session.scalar(stmt.limit(1)) is not None

    def account_used_by_student(
        self, account: str, *, exclude_id: Optional[str] = None
    ) -> bool:
        """兼容查询：仅报告文本是否出现在学生命名空间，不用于拒绝写入。"""
        stmt = select(User.id).where(
            User.role == "student",
            or_(User.student_id == account, User.account == account),
        )
        if exclude_id is not None:
            stmt = stmt.where(User.id != exclude_id)
        return self._session.scalar(stmt.limit(1)) is not None

    def student_id_exists(self, student_id: str, *, exclude_id: Optional[str] = None) -> bool:
        stmt = select(User.id).where(User.student_id == student_id)
        if exclude_id is not None:
            stmt = stmt.where(User.id != exclude_id)
        return self._session.scalar(stmt.limit(1)) is not None

    def email_exists(self, email: str, *, exclude_id: Optional[str] = None) -> bool:
        normalized = email.strip().lower()
        if not normalized:
            return False
        stmt = select(User.id).where(func.lower(User.email) == normalized)
        if exclude_id is not None:
            stmt = stmt.where(User.id != exclude_id)
        return self._session.scalar(stmt.limit(1)) is not None

    def admin_count(self, *, exclude_id: Optional[str] = None) -> int:
        stmt = select(func.count(User.id)).where(User.role == "admin")
        if exclude_id is not None:
            stmt = stmt.where(User.id != exclude_id)
        return int(self._session.scalar(stmt) or 0)

    def teacher_is_in_use(self, teacher_id: str) -> bool:
        """教师是否仍拥有班级或课程；用于删除/角色变更保护。"""
        has_class = self._session.scalar(
            select(Class.id).where(Class.teacher_id == teacher_id).limit(1)
        )
        if has_class is not None:
            return True
        has_course = self._session.scalar(
            select(Course.id).where(Course.teacher_id == teacher_id).limit(1)
        )
        return has_course is not None

    def student_id_exists_in_school(
        self, student_id: str, school: str, *, exclude_id: Optional[str] = None
    ) -> bool:
        """判断某学号在指定学校内是否已存在（学号仅在同校内唯一）。

        通过 ``User.class_id -> Class.school`` 关联学校；无班级（``class_id`` 为空）
        的学生不参与校内查重。
        """
        stmt = (
            select(User.id)
            .join(Class, User.class_id == Class.id)
            .where(
                User.role == "student",
                User.student_id == student_id,
                Class.school == school,
            )
        )
        if exclude_id is not None:
            stmt = stmt.where(User.id != exclude_id)
        return self._session.scalar(stmt.limit(1)) is not None

    def get_student_by_school_and_id(self, school: str, student_id: str) -> Optional[User]:
        """按「学校 + 学号」查找学生（用于学生登录）。

        若同校同学号存在多条（理论上不应发生），返回任意一条。
        """
        stmt = (
            select(User)
            .join(Class, User.class_id == Class.id)
            .where(
                User.role == "student",
                User.student_id == student_id,
                Class.school == school,
            )
            .limit(1)
        )
        return self._session.scalar(stmt)

    def list_schools(self) -> list[str]:
        """返回已创建班级中去重、排序后的学校名称列表（供学生登录下拉选择）。"""
        rows = self._session.scalars(select(Class.school)).all()
        return sorted({s for s in rows if s})

    def class_exists(self, class_id: str) -> bool:
        return (
            self._session.scalar(
                select(Class.id).where(Class.id == class_id).limit(1)
            )
            is not None
        )

    def course_exists(self, course_id: str) -> bool:
        return (
            self._session.scalar(
                select(Course.id).where(Course.id == course_id).limit(1)
            )
            is not None
        )

    def assignment_exists(self, assignment_id: str) -> bool:
        return (
            self._session.scalar(
                select(Assignment.id)
                .where(Assignment.id == assignment_id)
                .limit(1)
            )
            is not None
        )

    # ------------------------------------------------------------------ #
    # 查询：单条                                                          #
    # ------------------------------------------------------------------ #

    def get_user(self, user_id: str) -> Optional[User]:
        return self._session.get(User, user_id)

    def get_user_by_account(
        self, account: str, *, roles: Optional[Sequence[str]] = None
    ) -> Optional[User]:
        stmt = select(User).where(User.account == account)
        if roles is not None:
            stmt = stmt.where(User.role.in_(list(roles)))
        return self._session.scalar(stmt.limit(1))

    def get_class(self, class_id: str) -> Optional[Class]:
        return self._session.get(Class, class_id)

    def get_course(self, course_id: str) -> Optional[Course]:
        return self._session.get(Course, course_id)

    def get_assignment(self, assignment_id: str) -> Optional[Assignment]:
        return self._session.get(Assignment, assignment_id)

    def get_submission(self, submission_id: str) -> Optional[Submission]:
        return self._session.get(Submission, submission_id)

    def get_submission_for(self, student_id: str, assignment_id: str) -> Optional[Submission]:
        stmt = (
            select(Submission)
            .where(Submission.student_id == student_id, Submission.assignment_id == assignment_id)
            .limit(1)
        )
        return self._session.scalar(stmt)

    def get_archive(self, archive_id: str) -> Optional[AssignmentArchive]:
        return self._session.get(AssignmentArchive, archive_id)

    def get_archive_by_assignment(
        self, assignment_id: str
    ) -> Optional[AssignmentArchive]:
        return self._session.scalar(
            select(AssignmentArchive)
            .where(AssignmentArchive.assignment_id == assignment_id)
            .limit(1)
        )

    def published_archive_for_assignment(
        self, assignment_id: str
    ) -> Optional[AssignmentArchive]:
        return self._session.scalar(
            select(AssignmentArchive)
            .where(
                AssignmentArchive.assignment_id == assignment_id,
                AssignmentArchive.archived_at.is_not(None),
            )
            .limit(1)
        )

    def archive_exists_for_assignment(self, assignment_id: str) -> bool:
        return (
            self._session.scalar(
                select(AssignmentArchive.id)
                .where(AssignmentArchive.assignment_id == assignment_id)
                .limit(1)
            )
            is not None
        )

    def active_archive_exists_for_assignment(self, assignment_id: str) -> bool:
        """Return whether this assignment still has an archive awaiting removal.

        A ``deleted`` row is a retention tombstone, not an archive that can be
        downloaded or still owns storage objects.  It must keep blocking edits
        and re-archiving, but it must not make ordinary assignment deletion
        impossible forever.
        """

        return (
            self._session.scalar(
                select(AssignmentArchive.id)
                .where(
                    AssignmentArchive.assignment_id == assignment_id,
                    AssignmentArchive.status != "deleted",
                )
                .limit(1)
            )
            is not None
        )

    def archive_exists_for_course(self, course_id: str) -> bool:
        return (
            self._session.scalar(
                select(AssignmentArchive.id)
                .where(AssignmentArchive.course_id == course_id)
                .limit(1)
            )
            is not None
        )

    def active_archive_exists_for_course(self, course_id: str) -> bool:
        return (
            self._session.scalar(
                select(AssignmentArchive.id)
                .where(
                    AssignmentArchive.course_id == course_id,
                    AssignmentArchive.status != "deleted",
                )
                .limit(1)
            )
            is not None
        )

    def archive_exists_for_class(self, class_id: str) -> bool:
        return (
            self._session.scalar(
                select(AssignmentArchive.id)
                .join(Assignment, Assignment.id == AssignmentArchive.assignment_id)
                .join(Course, Course.id == Assignment.course_id)
                .where(Course.class_id == class_id)
                .limit(1)
            )
            is not None
        )

    def active_archive_exists_for_class(self, class_id: str) -> bool:
        return (
            self._session.scalar(
                select(AssignmentArchive.id)
                .join(Assignment, Assignment.id == AssignmentArchive.assignment_id)
                .join(Course, Course.id == Assignment.course_id)
                .where(
                    Course.class_id == class_id,
                    AssignmentArchive.status != "deleted",
                )
                .limit(1)
            )
            is not None
        )

    def list_published_archives_for_course(
        self, course_id: str
    ) -> list[AssignmentArchive]:
        return list(
            self._session.scalars(
                select(AssignmentArchive)
                .where(
                    AssignmentArchive.course_id == course_id,
                    AssignmentArchive.archived_at.is_not(None),
                )
                .order_by(AssignmentArchive.archived_at, AssignmentArchive.id)
            ).all()
        )

    def list_archives(
        self,
        *,
        page: int,
        page_size: int,
        query: str = "",
        status: Optional[str] = None,
    ) -> tuple[list[AssignmentArchive], int]:
        conditions = []
        normalized_query = query.strip()
        if normalized_query:
            pattern = f"%{normalized_query.lower()}%"
            conditions.append(
                or_(
                    func.lower(AssignmentArchive.assignment_title).like(pattern),
                    func.lower(AssignmentArchive.course_name).like(pattern),
                    func.lower(AssignmentArchive.teacher_name).like(pattern),
                    func.lower(AssignmentArchive.filename).like(pattern),
                    func.lower(AssignmentArchive.id).like(pattern),
                    func.lower(AssignmentArchive.assignment_id).like(pattern),
                )
            )
        if status:
            conditions.append(AssignmentArchive.status == status)
        total = int(
            self._session.scalar(
                select(func.count(AssignmentArchive.id)).where(*conditions)
            )
            or 0
        )
        items = list(
            self._session.scalars(
                select(AssignmentArchive)
                .where(*conditions)
                .order_by(
                    AssignmentArchive.created_at.desc(),
                    AssignmentArchive.id.desc(),
                )
                .offset((page - 1) * page_size)
                .limit(page_size)
            ).all()
        )
        return items, total

    def list_archive_eligible_assignments(
        self, *, now: datetime
    ) -> list[tuple[Assignment, Course]]:
        archived_exists = (
            select(AssignmentArchive.id)
            .where(AssignmentArchive.assignment_id == Assignment.id)
            .exists()
        )
        rows = self._session.execute(
            select(Assignment, Course)
            .join(Course, Course.id == Assignment.course_id)
            .where(Assignment.deadline <= now, ~archived_exists)
            .order_by(Assignment.deadline.desc(), Assignment.id.desc())
        ).all()
        return [(assignment, course) for assignment, course in rows]

    def create_archive(
        self,
        *,
        assignment: Assignment,
        course: Course,
        snapshot_json: str,
        created_at: datetime,
        id: Optional[str] = None,
    ) -> AssignmentArchive:
        teacher = self.get_user(course.teacher_id)
        archive = AssignmentArchive(
            id=id or new_id(),
            assignment_id=assignment.id,
            course_id=course.id,
            teacher_id=course.teacher_id,
            status="queued",
            progress=0,
            assignment_title=assignment.title,
            course_name=course.name,
            teacher_name=(teacher.name or teacher.account) if teacher is not None else "",
            storage_id=None,
            filename=None,
            sha256=None,
            archive_size=None,
            original_size=0,
            file_count=0,
            archived_at=None,
            teacher_expires_at=None,
            cleanup_status="pending",
            reminder_sent_at=None,
            error_message=None,
            deleted_at=None,
            deleted_by=None,
            snapshot_json=snapshot_json,
            created_at=created_at,
            updated_at=created_at,
        )
        self._session.add(archive)
        self._session.flush()
        return archive

    # ------------------------------------------------------------------ #
    # 查询：列表                                                          #
    # ------------------------------------------------------------------ #

    def list_users(self, *, roles: Optional[Sequence[str]] = None) -> list[User]:
        stmt = select(User)
        if roles is not None:
            stmt = stmt.where(User.role.in_(list(roles)))
        return list(self._session.scalars(stmt.order_by(User.created_at, User.id)).all())

    def list_students(
        self,
        *,
        class_id: Optional[str] = None,
        teacher_id: Optional[str] = None,
        student_id: Optional[str] = None,
    ) -> list[User]:
        stmt = select(User).where(User.role == "student")
        if class_id is not None:
            stmt = stmt.where(User.class_id == class_id)
        if teacher_id is not None:
            stmt = stmt.join(Class, User.class_id == Class.id).where(
                Class.teacher_id == teacher_id
            )
        if student_id is not None:
            stmt = stmt.where(User.id == student_id)
        return list(self._session.scalars(stmt.order_by(User.created_at, User.id)).all())

    def teacher_names_by_id(self, teacher_ids: Iterable[str]) -> dict[str, str]:
        ids = {str(item) for item in teacher_ids if item}
        if not ids:
            return {}
        rows = self._session.execute(
            select(User.id, User.name, User.account).where(User.id.in_(ids))
        ).all()
        return {
            str(uid): str(name or account or "")
            for uid, name, account in rows
        }

    def list_classes(self, *, teacher_id: Optional[str] = None) -> list[Class]:
        stmt = select(Class)
        if teacher_id is not None:
            stmt = stmt.where(Class.teacher_id == teacher_id)
        return list(
            self._session.scalars(
                stmt.order_by(Class.created_at.desc(), Class.id.desc())
            ).all()
        )

    def list_courses(
        self,
        *,
        teacher_id: Optional[str] = None,
        class_id: Optional[str] = None,
    ) -> list[Course]:
        stmt = select(Course)
        if teacher_id is not None:
            stmt = stmt.join(Class, Course.class_id == Class.id).where(
                Course.teacher_id == teacher_id,
                Class.teacher_id == teacher_id,
            )
        if class_id is not None:
            stmt = stmt.where(Course.class_id == class_id)
        return list(
            self._session.scalars(
                stmt.order_by(Course.created_at.desc(), Course.id.desc())
            ).all()
        )

    def list_assignments(
        self,
        *,
        course_id: Optional[str] = None,
        class_id: Optional[str] = None,
        teacher_id: Optional[str] = None,
    ) -> list[Assignment]:
        stmt = select(Assignment)
        if course_id is not None:
            stmt = stmt.where(Assignment.course_id == course_id)
        if class_id is not None or teacher_id is not None:
            stmt = stmt.join(Course, Assignment.course_id == Course.id)
        if class_id is not None:
            stmt = stmt.where(Course.class_id == class_id)
        if teacher_id is not None:
            stmt = stmt.join(Class, Course.class_id == Class.id).where(
                Course.teacher_id == teacher_id,
                Class.teacher_id == teacher_id,
            )
        return list(
            self._session.scalars(
                stmt.order_by(Assignment.created_at.desc(), Assignment.id.desc())
            ).all()
        )

    def list_submissions(
        self,
        *,
        student_id: Optional[str] = None,
        assignment_id: Optional[str] = None,
        course_id: Optional[str] = None,
        teacher_id: Optional[str] = None,
    ) -> list[Submission]:
        stmt = select(Submission)
        if student_id is not None:
            stmt = stmt.where(Submission.student_id == student_id)
        if assignment_id is not None:
            stmt = stmt.where(Submission.assignment_id == assignment_id)
        if course_id is not None or teacher_id is not None:
            stmt = stmt.join(Assignment, Submission.assignment_id == Assignment.id)
        if course_id is not None:
            stmt = stmt.where(Assignment.course_id == course_id)
        if teacher_id is not None:
            stmt = (
                stmt.join(Course, Assignment.course_id == Course.id)
                .join(Class, Course.class_id == Class.id)
                .where(
                    Course.teacher_id == teacher_id,
                    Class.teacher_id == teacher_id,
                )
            )
        return list(
            self._session.scalars(
                stmt.order_by(Submission.submitted_at, Submission.id)
            ).all()
        )

    # ------------------------------------------------------------------ #
    # 创建                                                                #
    # ------------------------------------------------------------------ #

    def create_user(
        self,
        *,
        role: str,
        account: str,
        name: Optional[str] = None,
        email: Optional[str] = None,
        password: Optional[str] = None,
        student_id: Optional[str] = None,
        class_id: Optional[str] = None,
        created_at: Optional[datetime] = None,
        id: Optional[str] = None,
    ) -> User:
        user = User(
            id=id or new_id(),
            role=role,
            account=account,
            name=name,
            email=email,
            password=password,
            student_id=student_id,
            class_id=class_id,
            created_at=created_at or now_cn_naive(),
        )
        self._session.add(user)
        self._session.flush()
        self._sync_identity_key(user)
        return user

    def update_staff_user(
        self,
        user_id: str,
        *,
        role: str,
        account: str,
        name: Optional[str],
        email: Optional[str],
        password: Optional[str],
    ) -> Optional[User]:
        """Update a staff account and its uniqueness key atomically."""

        user = self.get_user(user_id)
        if user is None:
            return None
        user.role = role
        user.account = normalize_account(account)
        user.name = name
        user.email = email
        if password is not None:
            user.password = password
        self._sync_identity_key(user, flush=False)
        try:
            self._session.flush()
        except IntegrityError as error:
            raise_if_constraint_conflict(error)
            raise
        return user

    def update_student(
        self,
        student_id: str,
        *,
        new_student_id: str,
        name: str,
        email: Optional[str],
        password: Optional[str],
        class_id: Optional[str] = None,
        email_verified: Optional[bool] = None,
    ) -> Optional[User]:
        """Update a student, optionally transferring class/school atomically."""

        user = self.get_user(student_id)
        if user is None:
            return None
        if class_id is not None:
            user.class_id = class_id
        user.student_id = new_student_id
        user.account = new_student_id
        user.name = name
        user.email = email
        if email_verified is not None:
            user.email_verified = email_verified
        if password is not None:
            user.password = password
        self._sync_identity_key(user, flush=False)
        try:
            self._session.flush()
        except IntegrityError as error:
            raise_if_constraint_conflict(error)
            raise
        return user

    def update_class_details(
        self,
        class_id: str,
        *,
        school: str,
        grade: str,
        major: str,
        logo: Optional[str],
    ) -> Optional[Class]:
        """Update a class and refresh all student school keys atomically."""

        clazz = self.get_class(class_id)
        if clazz is None:
            return None
        clazz.school = school
        clazz.grade = grade
        clazz.major = major
        clazz.logo = logo
        for student in self.list_students(class_id=class_id):
            self._sync_identity_key(student, school=school, flush=False)
        try:
            self._session.flush()
        except IntegrityError as error:
            raise_if_constraint_conflict(error)
            raise
        return clazz

    def create_class(
        self,
        *,
        school: str,
        grade: str,
        major: str,
        teacher_id: str,
        logo: Optional[str] = None,
        created_at: Optional[datetime] = None,
        id: Optional[str] = None,
    ) -> Class:
        clazz = Class(
            id=id or new_id(),
            school=school,
            grade=grade,
            major=major,
            logo=logo,
            teacher_id=teacher_id,
            created_at=created_at or now_cn_naive(),
        )
        self._session.add(clazz)
        self._session.flush()
        return clazz

    def create_course(
        self,
        *,
        semester: str,
        name: str,
        class_id: str,
        teacher_id: str,
        created_at: Optional[datetime] = None,
        id: Optional[str] = None,
    ) -> Course:
        course = Course(
            id=id or new_id(),
            semester=semester,
            name=name,
            class_id=class_id,
            teacher_id=teacher_id,
            created_at=created_at or now_cn_naive(),
        )
        self._session.add(course)
        self._session.flush()
        return course

    def create_assignment(
        self,
        *,
        title: str,
        course_id: str,
        allowed_extensions: Sequence[str],
        deadline: datetime,
        content: str = "",
        max_file_size_mb: int = 5,
        created_at: Optional[datetime] = None,
        id: Optional[str] = None,
    ) -> Assignment:
        assignment = Assignment(
            id=id or new_id(),
            title=title,
            content=content,
            course_id=course_id,
            allowed_extensions=list(allowed_extensions),
            max_file_size_mb=max_file_size_mb,
            deadline=deadline,
            created_at=created_at or now_cn_naive(),
        )
        self._session.add(assignment)
        self._session.flush()
        return assignment

    def create_submission(
        self,
        *,
        student_id: str,
        assignment_id: str,
        files: Sequence[dict[str, Any]],
        comment: str,
        submitted_at: datetime,
        id: Optional[str] = None,
    ) -> Submission:
        submission = Submission(
            id=id or new_id(),
            student_id=student_id,
            assignment_id=assignment_id,
            files=list(files),
            comment=comment,
            submitted_at=submitted_at,
        )
        self._session.add(submission)
        self._session.flush()
        return submission

    def upsert_submission(
        self,
        *,
        student_id: str,
        assignment_id: str,
        files: Sequence[dict[str, Any]],
        comment: str,
        submitted_at: datetime,
    ) -> Submission:
        """学生对同一作业重复提交时覆盖既有记录，否则新建。"""
        existing = self.get_submission_for(student_id, assignment_id)
        if existing is not None:
            existing.files = list(files)
            existing.comment = comment
            existing.submitted_at = submitted_at
            self._session.flush()
            return existing
        return self.create_submission(
            student_id=student_id,
            assignment_id=assignment_id,
            files=files,
            comment=comment,
            submitted_at=submitted_at,
        )

    # ------------------------------------------------------------------ #
    # 删除（含级联）                                                      #
    # ------------------------------------------------------------------ #

    def delete_user(self, user_id: str) -> None:
        user = self._session.get(User, user_id)
        if user is not None:
            self._session.delete(user)
            self._session.flush()

    def delete_student(self, student_id: str) -> None:
        """删除学生并清理其提交记录。"""
        student = self._session.get(User, student_id)
        if student is None:
            return
        for sub in list(student.submissions):
            self._session.delete(sub)
        self._session.delete(student)
        self._session.flush()

    def delete_class(self, class_id: str) -> None:
        """删除班级：级联删除其学生、课程、课程下作业及相关提交记录。"""
        clazz = self._session.get(Class, class_id)
        if clazz is None:
            return
        # 课程 -> 作业 -> 提交。
        for course in self.list_courses(class_id=class_id):
            self.delete_course(course.id)
        # 学生及其提交。
        for student in self.list_students(class_id=class_id):
            self.delete_student(student.id)
        self._session.delete(clazz)
        self._session.flush()

    def delete_course(self, course_id: str) -> None:
        """删除课程：级联删除其作业及相关提交记录。"""
        course = self._session.get(Course, course_id)
        if course is None:
            return
        for assignment in self.list_assignments(course_id=course_id):
            self.delete_assignment(assignment.id)
        self._session.delete(course)
        self._session.flush()

    def delete_assignment(self, assignment_id: str) -> None:
        """删除作业并清理其提交记录。"""
        assignment = self._session.get(Assignment, assignment_id)
        if assignment is None:
            return
        archive = self.get_archive_by_assignment(assignment_id)
        if archive is not None and archive.status == "deleted":
            # The retained tombstone still carries the audit snapshot, but its
            # FK must be removed before the assignment itself can be deleted.
            # A non-deleted archive is intentionally left in place so the FK
            # remains a second line of defence for direct repository callers.
            self._session.delete(archive)
            self._session.flush()
        for sub in list(assignment.submissions):
            self._session.delete(sub)
        self._session.delete(assignment)
        self._session.flush()
