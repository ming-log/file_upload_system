"""F 组测试迁移共用的隔离夹具与构造器。

这里只放测试侧、无真实 I/O 的辅助代码：每个测试仍自行创建内存 SQLite、
Repository、CurrentUser 与 FakeStorage。不会读取 ``.env``，也不会连接真实
数据库、SMTP 或对象存储。
"""

from __future__ import annotations

import io
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterator, Optional

from starlette.datastructures import UploadFile

from app.api.deps import CurrentUser
from app.db import create_all, create_db_engine, create_session_factory
from app.models import Assignment, Class, Course, User
from app.repository import Repository
from app.services.auth_service import AuthService


@contextmanager
def fresh_repository() -> Iterator[Repository]:
    """创建一套独立的内存 SQLite/Repository，并在退出时释放引擎。"""
    engine = create_db_engine("sqlite+pysqlite:///:memory:")
    create_all(engine)
    session = create_session_factory(engine)()
    try:
        yield Repository(session)
    finally:
        session.close()
        engine.dispose()


@dataclass(frozen=True)
class Scene:
    """一条教师/班级/课程/作业/学生关联链。"""

    teacher: User
    clazz: Class
    course: Course
    assignment: Assignment
    student: User


def seed_scene(
    repo: Repository,
    *,
    now: datetime,
    school: str = "清华大学",
    teacher_account: str = "teacher-fixture",
    teacher_password: str = "teacher-pass",
    student_id: str = "student-fixture",
    student_name: str = "测试学生",
    student_email: Optional[str] = "student@example.com",
    student_password: str = "student-pass",
    student_verified: bool = True,
) -> Scene:
    """播种当前接口所需的最小完整关联链。"""
    with repo.transaction():
        teacher = repo.create_user(
            role="teacher",
            account=teacher_account,
            name="测试教师",
            email=f"{teacher_account}@example.com",
            password=teacher_password,
        )
        clazz = repo.create_class(
            school=school,
            grade="2026",
            major="软件工程",
            teacher_id=teacher.id,
        )
        course = repo.create_course(
            semester="2026秋",
            name="测试课程",
            class_id=clazz.id,
            teacher_id=teacher.id,
        )
        assignment = repo.create_assignment(
            title="测试作业",
            content="请提交 PDF",
            course_id=course.id,
            allowed_extensions=[".pdf"],
            max_file_size_mb=5,
            deadline=now + timedelta(days=1),
        )
        student = repo.create_user(
            role="student",
            account=student_id,
            name=student_name,
            email=student_email,
            password=student_password,
            student_id=student_id,
            class_id=clazz.id,
        )
        student.email_verified = student_verified
    return Scene(teacher, clazz, course, assignment, student)


def current_user(user: User, *, email_verified: Optional[bool] = None) -> CurrentUser:
    """把 ORM 用户转换为路由依赖所需的 CurrentUser。"""
    return CurrentUser(
        role=user.role,
        account=user.account,
        user_id=user.id,
        email_verified=(
            bool(user.email_verified) if email_verified is None else email_verified
        ),
    )


def staff_token(repo: Repository, account: str, password: str, now: datetime) -> str:
    result = AuthService(repo).login(account, password, now)
    assert result.ok and result.token is not None
    return result.token


def student_token(
    repo: Repository, school: str, student_id: str, password: str, now: datetime
) -> str:
    result = AuthService(repo).login_student(school, student_id, password, now)
    assert result.ok and result.token is not None
    return result.token


def upload_file(filename: str, content: bytes = b"payload") -> UploadFile:
    """构造 Starlette UploadFile，不触碰磁盘。"""
    return UploadFile(filename=filename, file=io.BytesIO(content))
