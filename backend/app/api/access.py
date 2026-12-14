"""对象级访问范围校验。

管理员拥有全局权限；教师仅能管理本人班级、课程、作业及其提交；学生仅能读取
本班课程/作业和本人提交。列表过滤由 Repository 下推 SQL，详情与写入统一经过本模块。
"""

from __future__ import annotations

from app.api.deps import CurrentUser
from app.api.errors import http_exception_for
from app.core.errors import ErrorCode
from app.models import Assignment, Class, Course, Submission
from app.repository import Repository

__all__ = [
    "require_manage_class",
    "require_manage_course",
    "require_manage_assignment",
    "require_enrolled_assignment",
    "require_accessible_submission",
]


def _forbidden(message: str = "权限不足：资源不属于当前账户") -> None:
    raise http_exception_for(ErrorCode.FORBIDDEN, message=message)


def require_manage_class(
    repository: Repository, current: CurrentUser, class_id: str
) -> Class:
    clazz = repository.get_class(class_id)
    if clazz is None:
        raise http_exception_for(ErrorCode.CLASS_NOT_FOUND)
    if current.role == "admin":
        return clazz
    if current.role == "teacher" and clazz.teacher_id == current.user_id:
        return clazz
    _forbidden("权限不足：只能管理本人负责的班级")
    raise AssertionError("unreachable")


def require_manage_course(
    repository: Repository, current: CurrentUser, course_id: str
) -> Course:
    course = repository.get_course(course_id)
    if course is None:
        raise http_exception_for(ErrorCode.COURSE_NOT_FOUND)
    if current.role == "admin":
        return course
    clazz = repository.get_class(course.class_id)
    if (
        current.role == "teacher"
        and course.teacher_id == current.user_id
        and clazz is not None
        and clazz.teacher_id == current.user_id
    ):
        return course
    _forbidden("权限不足：只能管理本人负责的课程")
    raise AssertionError("unreachable")


def require_manage_assignment(
    repository: Repository, current: CurrentUser, assignment_id: str
) -> Assignment:
    assignment = repository.get_assignment(assignment_id)
    if assignment is None:
        raise http_exception_for(ErrorCode.ASSIGNMENT_NOT_FOUND)
    require_manage_course(repository, current, assignment.course_id)
    return assignment


def require_enrolled_assignment(
    repository: Repository, current: CurrentUser, assignment_id: str
) -> tuple[Assignment, Course, Class]:
    """学生只能访问本人班级课程下的作业。"""
    assignment = repository.get_assignment(assignment_id)
    if assignment is None:
        raise http_exception_for(ErrorCode.ASSIGNMENT_NOT_FOUND)
    if current.role != "student":
        _forbidden()
    student = repository.get_user(current.user_id)
    if student is None or not student.class_id:
        _forbidden("学生账号未关联班级")
    course = repository.get_course(assignment.course_id)
    clazz = repository.get_class(course.class_id) if course is not None else None
    if (
        course is None
        or clazz is None
        or student.class_id != course.class_id
    ):
        _forbidden("权限不足：只能访问本班作业")
    return assignment, course, clazz


def require_accessible_submission(
    repository: Repository, current: CurrentUser, submission_id: str
) -> Submission:
    submission = repository.get_submission(submission_id)
    if submission is None:
        raise http_exception_for(ErrorCode.ASSIGNMENT_NOT_FOUND, message="提交记录不存在")
    if current.role == "student":
        if submission.student_id != current.user_id:
            _forbidden("权限不足：只能访问本人提交")
        require_enrolled_assignment(repository, current, submission.assignment_id)
    else:
        require_manage_assignment(repository, current, submission.assignment_id)
    return submission
