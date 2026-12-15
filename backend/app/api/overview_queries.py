"""按登录人范围下推 SQL 的页面读数查询。

本模块只负责构造和读取页面聚合查询，不改变既有资源路由。所有查询均从数据库
读取当前账户可见范围，避免先取全集再由浏览器过滤或逐行补充统计。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, aliased

from app.models import Assignment, Class, Course, Submission, User

__all__ = [
    "StudentLearningData",
    "ClassSummaryData",
    "AssignmentSummaryData",
    "RosterContextData",
    "RosterPage",
    "load_student_learning",
    "load_class_summaries",
    "load_class_summary_json",
    "load_assignment_summaries",
    "load_assignment_summary_json",
    "load_roster_context",
    "load_roster_page",
]

RosterStatus = Literal["all", "submitted", "missing"]


@dataclass(frozen=True)
class StudentLearningData:
    courses: list[Course]
    assignments: list[Assignment]
    submissions: list[Submission]


@dataclass(frozen=True)
class ClassSummaryData:
    clazz: Class
    student_count: int
    course_count: int
    assignment_count: int
    submission_count: int
    teacher_name: str = ""


@dataclass(frozen=True)
class AssignmentSummaryData:
    id: str
    title: str
    content: str
    course_id: str
    allowed_extensions: list[str]
    max_file_size_mb: int
    deadline: datetime
    created_at: datetime
    course_name: str
    class_id: str
    student_count: int
    submitted_count: int
    teacher_name: str = ""

    @property
    def missing_count(self) -> int:
        return max(0, self.student_count - self.submitted_count)


@dataclass(frozen=True)
class RosterContextData:
    assignment: Assignment
    course: Course
    clazz: Class


@dataclass(frozen=True)
class RosterPage:
    rows: list[tuple[User, Submission | None]]
    page: int
    page_size: int
    filtered_total: int
    page_count: int
    has_next: bool
    has_previous: bool
    student_count: int
    submitted_count: int
    missing_count: int


def load_student_learning(
    session: Session,
    *,
    student_user_id: str,
) -> StudentLearningData:
    """一次 SQL 读取学生本班全部课程、作业与本人提交。

    ``User.class_id`` 作为 SQL 子查询直接约束课程范围；提交只连接当前登录学生，
    不读取同班其他同学的提交。
    """
    class_id_subquery = (
        select(User.class_id)
        .where(
            User.id == student_user_id,
            User.role == "student",
            User.class_id.is_not(None),
        )
        .limit(1)
        .scalar_subquery()
    )
    stmt = (
        select(Course, Assignment, Submission)
        .where(Course.class_id == class_id_subquery)
        .outerjoin(Assignment, Assignment.course_id == Course.id)
        .outerjoin(
            Submission,
            and_(
                Submission.assignment_id == Assignment.id,
                Submission.student_id == student_user_id,
            ),
        )
        .order_by(Course.created_at, Course.id, Assignment.deadline, Assignment.id)
    )

    courses: dict[str, Course] = {}
    assignments: dict[str, Assignment] = {}
    submissions: dict[str, Submission] = {}
    for course, assignment, submission in session.execute(stmt).all():
        courses[course.id] = course
        if assignment is not None:
            assignments[assignment.id] = assignment
        if submission is not None:
            submissions[submission.id] = submission
    return StudentLearningData(
        courses=list(courses.values()),
        assignments=list(assignments.values()),
        submissions=list(submissions.values()),
    )


def _class_summary_query(teacher_id: str | None):
    """Build the set-based class summary source shared by all response modes."""
    student_counts = (
        select(
            User.class_id.label("class_id"),
            func.count(User.id).label("student_count"),
        )
        .where(User.role == "student", User.class_id.is_not(None))
        .group_by(User.class_id)
        .subquery("student_counts")
    )
    course_counts = (
        select(
            Course.class_id.label("class_id"),
            func.count(Course.id).label("course_count"),
        )
        .group_by(Course.class_id)
        .subquery("course_counts")
    )
    content_counts = (
        select(
            Course.class_id.label("class_id"),
            func.count(func.distinct(Assignment.id)).label("assignment_count"),
            func.count(Submission.id).label("submission_count"),
        )
        .select_from(Course)
        .outerjoin(Assignment, Assignment.course_id == Course.id)
        .outerjoin(Submission, Submission.assignment_id == Assignment.id)
        .group_by(Course.class_id)
        .subquery("content_counts")
    )
    teacher_user = aliased(User, name="class_teacher")
    stmt = select(
        Class,
        func.coalesce(student_counts.c.student_count, 0).label("student_count"),
        func.coalesce(course_counts.c.course_count, 0).label("course_count"),
        func.coalesce(content_counts.c.assignment_count, 0).label("assignment_count"),
        func.coalesce(content_counts.c.submission_count, 0).label("submission_count"),
        func.coalesce(
            func.nullif(teacher_user.name, ""),
            teacher_user.account,
            "",
        ).label("teacher_name"),
    ).outerjoin(
        student_counts, student_counts.c.class_id == Class.id
    ).outerjoin(
        course_counts, course_counts.c.class_id == Class.id
    ).outerjoin(
        content_counts, content_counts.c.class_id == Class.id
    ).outerjoin(
        teacher_user, teacher_user.id == Class.teacher_id
    )
    if teacher_id is not None:
        stmt = stmt.where(Class.teacher_id == teacher_id)
    return stmt.order_by(Class.created_at.desc(), Class.id.desc())


def load_class_summaries(
    session: Session,
    *,
    teacher_id: str | None,
) -> list[ClassSummaryData]:
    """一次 SQL 返回班级及删除影响所需的全量计数。

    The former query evaluated four correlated scalar subqueries for every
    class.  A correlated submission count re-scanned the same assignment graph
    once per row, so cost grew with classes × assignments.  These grouped
    pre-aggregates scan each relation once and let SQLite materialize the small
    count maps before joining them to the class list.
    """
    stmt = _class_summary_query(teacher_id)

    return [
        ClassSummaryData(
            clazz=clazz,
            student_count=int(student_total or 0),
            course_count=int(course_total or 0),
            assignment_count=int(assignment_total or 0),
            submission_count=int(submission_total or 0),
            teacher_name=str(teacher_name or ""),
        )
        for (
            clazz,
            student_total,
            course_total,
            assignment_total,
            submission_total,
            teacher_name,
        )
        in session.execute(stmt).all()
    ]


def load_class_summary_json(
    session: Session,
    *,
    teacher_id: str | None,
    server_now: str,
) -> str | None:
    """SQLite fast path that produces the class summary document in one SELECT."""
    if session.get_bind().dialect.name != "sqlite":
        return None
    ordered = _class_summary_query(teacher_id).subquery("ordered_classes")
    item = func.json_object(
        "id",
        ordered.c.id,
        "school",
        ordered.c.school,
        "grade",
        ordered.c.grade,
        "major",
        ordered.c.major,
        "logo",
        ordered.c.logo,
        "teacherId",
        ordered.c.teacher_id,
        "teacherName",
        ordered.c.teacher_name,
        "createdAt",
        func.strftime("%Y-%m-%d %H:%M:%S", ordered.c.created_at),
        "studentCount",
        ordered.c.student_count,
        "courseCount",
        ordered.c.course_count,
        "assignmentCount",
        ordered.c.assignment_count,
        "submissionCount",
        ordered.c.submission_count,
    )
    totals = func.json_object(
        "classCount",
        func.count(ordered.c.id),
        "studentCount",
        func.coalesce(func.sum(ordered.c.student_count), 0),
        "courseCount",
        func.coalesce(func.sum(ordered.c.course_count), 0),
        "assignmentCount",
        func.coalesce(func.sum(ordered.c.assignment_count), 0),
        "submissionCount",
        func.coalesce(func.sum(ordered.c.submission_count), 0),
    )
    stmt = select(
        func.json_object(
            "serverNow",
            server_now,
            "classes",
            func.json(func.json_group_array(item)),
            "totals",
            func.json(totals),
        )
    )
    try:
        payload = session.scalar(stmt)
    except OperationalError:
        session.rollback()
        return None
    return str(payload) if payload is not None else None


def _assignment_summary_query(teacher_id: str | None):
    """Build the set-based assignment list source shared by all response modes."""
    class_students = (
        select(
            User.class_id.label("class_id"),
            func.count(User.id).label("student_count"),
        )
        .where(User.role == "student", User.class_id.is_not(None))
        .group_by(User.class_id)
        .subquery("class_students")
    )
    course_students = (
        select(
            Course.id.label("course_id"),
            func.coalesce(class_students.c.student_count, 0).label("student_count"),
        )
        .outerjoin(class_students, class_students.c.class_id == Course.class_id)
        .subquery("course_students")
    )
    submission_counts = (
        select(
            Submission.assignment_id.label("assignment_id"),
            func.count(Submission.id).label("submitted_count"),
        )
        .join(Assignment, Submission.assignment_id == Assignment.id)
        .join(Course, Assignment.course_id == Course.id)
        .join(
            User,
            and_(
                User.id == Submission.student_id,
                User.class_id == Course.class_id,
                User.role == "student",
            ),
        )
        .group_by(Submission.assignment_id)
        .subquery("submission_counts")
    )
    teacher_user = aliased(User, name="course_teacher")
    stmt = (
        select(
            Assignment.id.label("assignment_id"),
            Assignment.title.label("title"),
            Assignment.content.label("content"),
            Assignment.course_id.label("course_id"),
            Assignment.allowed_extensions.label("allowed_extensions"),
            Assignment.max_file_size_mb.label("max_file_size_mb"),
            Assignment.deadline.label("deadline"),
            Assignment.created_at.label("created_at"),
            Course.name.label("course_name"),
            Course.class_id.label("class_id"),
            func.coalesce(course_students.c.student_count, 0).label("student_count"),
            func.coalesce(submission_counts.c.submitted_count, 0).label("submitted_count"),
            func.coalesce(
                func.nullif(teacher_user.name, ""),
                teacher_user.account,
                "",
            ).label("teacher_name"),
        )
        .join(Course, Assignment.course_id == Course.id)
        .join(Class, Course.class_id == Class.id)
        .outerjoin(teacher_user, teacher_user.id == Course.teacher_id)
        .outerjoin(course_students, course_students.c.course_id == Course.id)
        .outerjoin(
            submission_counts,
            submission_counts.c.assignment_id == Assignment.id,
        )
    )
    if teacher_id is not None:
        stmt = stmt.where(
            Course.teacher_id == teacher_id,
            Class.teacher_id == teacher_id,
        )
    stmt = stmt.order_by(Assignment.created_at.desc(), Assignment.id.desc())
    return stmt


def load_assignment_summaries(
    session: Session,
    *,
    teacher_id: str | None,
) -> list[AssignmentSummaryData]:
    """一次 SQL 返回作业及全班人数/已交人数，不再读取学生或提交明细。

    Student totals are built once per class, and submitted totals once per
    assignment.  The previous form repeated both correlated counts for every
    assignment (300 assignments in the capacity dataset) and repeatedly sought
    the class student set while serializing the list.
    """
    stmt = _assignment_summary_query(teacher_id)

    return [
        AssignmentSummaryData(
            id=assignment_id,
            title=title,
            content=content,
            course_id=course_id,
            allowed_extensions=list(allowed_extensions or []),
            max_file_size_mb=int(max_file_size_mb),
            deadline=deadline,
            created_at=created_at,
            course_name=course_name,
            class_id=class_id,
            student_count=int(student_total or 0),
            submitted_count=int(submitted_total or 0),
            teacher_name=str(teacher_name or ""),
        )
        for (
            assignment_id,
            title,
            content,
            course_id,
            allowed_extensions,
            max_file_size_mb,
            deadline,
            created_at,
            course_name,
            class_id,
            student_total,
            submitted_total,
            teacher_name,
        )
        in session.execute(stmt).all()
    ]


def load_assignment_summary_json(
    session: Session,
    *,
    teacher_id: str | None,
    server_now: str,
) -> str | None:
    """Serialize the SQLite assignment list inside SQL as one JSON document.

    The query remains a read-only, scoped SELECT.  This fast path exists only
    for SQLite: Python's GIL made materializing 300 SQLAlchemy rows and 300
    dictionaries the dominant cost under mixed 20-way read load, even though
    the aggregate SQL itself took about 20 ms.  The caller keeps the existing
    row-based path for PostgreSQL or older SQLite builds without JSON1.
    """
    if session.get_bind().dialect.name != "sqlite":
        return None
    ordered = _assignment_summary_query(teacher_id).subquery("ordered_assignments")
    item = func.json_object(
        "id",
        ordered.c.assignment_id,
        "title",
        ordered.c.title,
        "content",
        ordered.c.content,
        "courseId",
        ordered.c.course_id,
        "allowedFileTypes",
        func.json(ordered.c.allowed_extensions),
        "maxFileSizeMB",
        ordered.c.max_file_size_mb,
        "deadline",
        func.strftime("%Y-%m-%d %H:%M:%S", ordered.c.deadline),
        "createdAt",
        func.strftime("%Y-%m-%d %H:%M:%S", ordered.c.created_at),
        "courseName",
        ordered.c.course_name,
        "teacherName",
        ordered.c.teacher_name,
        "classId",
        ordered.c.class_id,
        "studentCount",
        ordered.c.student_count,
        "submittedCount",
        ordered.c.submitted_count,
        "missingCount",
        ordered.c.student_count - ordered.c.submitted_count,
    )
    stmt = select(
        func.json_object(
            "serverNow",
            server_now,
            "assignments",
            func.json(func.json_group_array(item)),
        )
    )
    try:
        payload = session.scalar(stmt)
    except OperationalError:
        # JSON1 is normally compiled into Python's SQLite.  A deployment using
        # an older/minimal build still gets the contract-compatible row path.
        session.rollback()
        return None
    return str(payload) if payload is not None else None


def _roster_conditions(
    assignment_id: str,
    class_id: str,
    *,
    status: RosterStatus,
    search: str,
) -> list[object]:
    conditions: list[object] = [
        User.role == "student",
        User.class_id == class_id,
    ]
    if status == "submitted":
        conditions.append(Submission.id.is_not(None))
    elif status == "missing":
        conditions.append(Submission.id.is_(None))

    normalized = search.strip()
    if normalized:
        conditions.append(
            or_(
                User.name.contains(normalized, autoescape=True),
                User.student_id.contains(normalized, autoescape=True),
                User.account.contains(normalized, autoescape=True),
            )
        )
    return conditions


def load_roster_context(session: Session, *, assignment_id: str) -> RosterContextData | None:
    """一次 SQL 读取名单页所需的作业、课程和班级关联。"""
    row = session.execute(
        select(Assignment, Course, Class)
        .join(Course, Assignment.course_id == Course.id)
        .join(Class, Course.class_id == Class.id)
        .where(Assignment.id == assignment_id)
        .limit(1)
    ).first()
    if row is None:
        return None
    assignment, course, clazz = row
    return RosterContextData(assignment=assignment, course=course, clazz=clazz)


def load_roster_page(
    session: Session,
    *,
    assignment_id: str,
    class_id: str,
    status: RosterStatus,
    search: str,
    page: int,
    page_size: int,
) -> RosterPage:
    """全班统计与名单页分离查询；名单始终从班级学生表左连接本人提交。"""
    submission_join = and_(
        Submission.assignment_id == assignment_id,
        Submission.student_id == User.id,
    )
    base = (
        select(User, Submission)
        .outerjoin(Submission, submission_join)
        .where(User.role == "student", User.class_id == class_id)
    )

    summary_row = session.execute(
        select(func.count(User.id), func.count(Submission.id))
        .select_from(User)
        .outerjoin(Submission, submission_join)
        .where(User.role == "student", User.class_id == class_id)
    ).one()
    student_count = int(summary_row[0] or 0)
    submitted_count = int(summary_row[1] or 0)

    filtered_stmt = (
        select(func.count(User.id))
        .select_from(User)
        .outerjoin(Submission, submission_join)
        .where(
            *_roster_conditions(
                assignment_id,
                class_id,
                status=status,
                search=search,
            )
        )
    )
    filtered_total = int(session.scalar(filtered_stmt) or 0)
    page_count = math.ceil(filtered_total / page_size) if filtered_total else 0
    offset = (page - 1) * page_size
    rows = list(
        session.execute(
            base.where(
                *_roster_conditions(
                    assignment_id,
                    class_id,
                    status=status,
                    search=search,
                )
            )
            .order_by(User.student_id, User.name, User.id)
            .offset(offset)
            .limit(page_size)
        ).all()
    )
    return RosterPage(
        rows=rows,
        page=page,
        page_size=page_size,
        filtered_total=filtered_total,
        page_count=page_count,
        has_next=page < page_count,
        has_previous=page > 1 and page_count > 0,
        student_count=student_count,
        submitted_count=submitted_count,
        missing_count=max(0, student_count - submitted_count),
    )


