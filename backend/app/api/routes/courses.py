"""课程路由。

列表按当前角色下推过滤：管理员全部、教师本人课程、学生本班课程。教师创建或修改
课程时同时校验原课程和新班级归属，禁止把课程挂到其他教师班级。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.access import require_manage_class, require_manage_course
from app.api.deps import CurrentUser, get_repository, require_roles
from app.api.errors import http_exception_for
from app.api.serializers import serialize_course
from app.core.errors import ErrorCode
from app.core.validators import validate_required
from app.repository import Repository

__all__ = ["router"]

router = APIRouter(prefix="/courses", tags=["courses"])


class CoursePayload(BaseModel):
    semester: str = Field(..., description="学期")
    name: str = Field(..., description="课程名称")
    classId: str = Field(..., description="关联班级标识")


def _validate_payload(body: CoursePayload) -> None:
    if not all(
        validate_required(value)
        for value in (body.semester, body.name, body.classId)
    ):
        raise http_exception_for(ErrorCode.MISSING_REQUIRED_FIELD)
    if len(body.semester.strip()) > 64 or len(body.name.strip()) > 50:
        raise http_exception_for(ErrorCode.FIELD_TOO_LONG)


@router.get("", summary="课程列表")
def list_courses(
    current: CurrentUser = Depends(require_roles("admin", "teacher", "student")),
    repository: Repository = Depends(get_repository),
) -> list[dict[str, Any]]:
    if current.role == "admin":
        courses = repository.list_courses()
    elif current.role == "teacher":
        courses = repository.list_courses(teacher_id=current.user_id)
    else:
        student = repository.get_user(current.user_id)
        courses = (
            repository.list_courses(class_id=student.class_id)
            if student is not None and student.class_id
            else []
        )
    teacher_names = repository.teacher_names_by_id(
        {course.teacher_id for course in courses}
    )
    return [
        serialize_course(c, teacher_name=teacher_names.get(c.teacher_id, ""))
        for c in courses
    ]


@router.post("", summary="创建课程")
def create_course(
    body: CoursePayload,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
) -> dict[str, Any]:
    _validate_payload(body)
    if current.role == "teacher":
        require_manage_class(repository, current, body.classId)
    elif not repository.class_exists(body.classId):
        raise http_exception_for(ErrorCode.CLASS_NOT_FOUND)
    with repository.transaction():
        course = repository.create_course(
            semester=body.semester.strip(),
            name=body.name.strip(),
            class_id=body.classId,
            teacher_id=current.user_id,
        )
    return serialize_course(course)


@router.put("/{course_id}", summary="更新课程")
def update_course(
    course_id: str,
    body: CoursePayload,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
) -> dict[str, Any]:
    course = require_manage_course(repository, current, course_id)
    _validate_payload(body)
    if current.role == "teacher":
        require_manage_class(repository, current, body.classId)
    elif not repository.class_exists(body.classId):
        raise http_exception_for(ErrorCode.CLASS_NOT_FOUND)
    with repository.transaction():
        if repository.archive_exists_for_course(course_id):
            raise HTTPException(
                status_code=409,
                detail={
                    "error_code": "COURSE_ARCHIVE_LOCKED",
                    "message": "课程存在归档记录，不能变更课程归属或名称",
                    "details": {},
                },
            )
        course.semester = body.semester.strip()
        course.name = body.name.strip()
        course.class_id = body.classId
    return serialize_course(course)


@router.delete("/{course_id}", summary="删除课程")
def delete_course(
    course_id: str,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
) -> dict[str, str]:
    require_manage_course(repository, current, course_id)
    with repository.transaction():
        if repository.active_archive_exists_for_course(course_id):
            raise HTTPException(
                status_code=409,
                detail={
                    "error_code": "ARCHIVE_DELETE_REQUIRED",
                    "message": "课程存在归档记录，不能级联删除作业与归档",
                    "details": {},
                },
            )
        repository.delete_course(course_id)
    return {"status": "ok"}
