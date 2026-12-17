"""班级与学生路由。

管理员可管理全部班级；教师只能管理本人创建/负责的班级及其中学生。学生接口不对
学生角色开放。学生创建与批量导入均要求每条记录显式提供独立初始密码（至少 6 位），
编辑时密码留空保留；响应永不返回密码。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError

from app.api.access import require_manage_class
from app.api.deps import (
    CurrentUser,
    get_auth_service,
    get_repository,
    now_provider,
    require_roles,
)
from app.api.errors import http_exception_for
from app.api.serializers import serialize_class, serialize_student
from app.core.errors import ErrorCode
from app.core.validators import validate_email, validate_required
from app.db_constraints import DatabaseConstraintConflict
from app.repository import Repository
from app.services.auth_service import AuthService
from app.services.password_service import hash_password, password_validation_error
from app.services.shared_auth_state import SharedAuthState, to_epoch_seconds

__all__ = ["router"]

router = APIRouter(tags=["classes"])


class ClassPayload(BaseModel):
    school: str = Field(..., description="学校")
    grade: str = Field(..., description="年级")
    major: str = Field(..., description="专业")
    logo: Optional[str] = Field(default=None, description="班级 LOGO（base64 data URL）")


class StudentPayload(BaseModel):
    studentId: str = Field(..., description="学号（同校唯一）")
    name: str = Field(..., description="姓名")
    email: str = Field(default="", description="邮箱（可选）")
    password: str = Field(
        default="",
        description="初始密码（创建必填，至少 6 位）；编辑留空表示不修改",
    )
    # Optional on update: setting it transfers the student to another managed
    # class.  Creation always uses the URL class_id.
    classId: Optional[str] = Field(default=None, description="目标班级 ID（编辑转班时使用）")


class BatchStudentsRequest(BaseModel):
    records: list[StudentPayload] = Field(default_factory=list)


class BatchFailureModel(BaseModel):
    row_id: int | str
    reason: str


class BatchResultResponse(BaseModel):
    success_count: int
    failure_count: int
    failures: list[BatchFailureModel] = Field(default_factory=list)


class ResetPasswordRequest(BaseModel):
    newPassword: str = Field(..., description="新密码（至少 6 位）")


class ResetPasswordResponse(BaseModel):
    status: str = Field(default="ok")
    revokedSessions: int = Field(default=0, description="被撤销的旧会话数")


def _student_error(
    repo: Repository,
    body: StudentPayload,
    school: str,
    *,
    exclude_id: Optional[str] = None,
    require_password: bool,
) -> Optional[str]:
    student_id = body.studentId.strip()
    name = body.name.strip()
    email = body.email.strip()
    if not validate_required(student_id) or not validate_required(name):
        return ErrorCode.MISSING_REQUIRED_FIELD.value
    if len(student_id) > 64 or len(name) > 64:
        return ErrorCode.FIELD_TOO_LONG.value
    if validate_required(email):
        if len(email) > 254 or not validate_email(email).ok:
            return ErrorCode.INVALID_EMAIL_FORMAT.value
        if repo.email_exists(email, exclude_id=exclude_id):
            return "邮箱已被其他账号使用"
    if repo.student_id_exists_in_school(student_id, school, exclude_id=exclude_id):
        return ErrorCode.DUPLICATE_STUDENT_ID.value
    if require_password or body.password != "":
        password_error = password_validation_error(body.password)
        if password_error is not None:
            return password_error
    return None


def _raise_student_error(reason: str) -> None:
    try:
        code = ErrorCode(reason)
    except ValueError:
        raise http_exception_for(ErrorCode.MISSING_REQUIRED_FIELD, message=reason)
    raise http_exception_for(code)


def _validate_class_payload(body: ClassPayload) -> None:
    values = (body.school.strip(), body.grade.strip(), body.major.strip())
    if not all(validate_required(value) for value in values):
        raise http_exception_for(ErrorCode.MISSING_REQUIRED_FIELD)
    if any(len(value) > 50 for value in values):
        raise http_exception_for(ErrorCode.FIELD_TOO_LONG)


def _student_has_archive(repository: Repository, student_id: str) -> bool:
    return any(
        repository.active_archive_exists_for_assignment(submission.assignment_id)
        for submission in repository.list_submissions(student_id=student_id)
    )


def _archive_delete_required(message: str) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "error_code": "ARCHIVE_DELETE_REQUIRED",
            "message": message,
            "details": {},
        },
    )


@router.get("/classes", summary="班级列表")
def list_classes(
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
) -> list[dict[str, Any]]:
    teacher_id = current.user_id if current.role == "teacher" else None
    classes = repository.list_classes(teacher_id=teacher_id)
    teacher_names = repository.teacher_names_by_id(
        {clazz.teacher_id for clazz in classes}
    )
    return [
        serialize_class(c, teacher_name=teacher_names.get(c.teacher_id, ""))
        for c in classes
    ]


@router.post("/classes", summary="创建班级")
def create_class(
    body: ClassPayload,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
) -> dict[str, Any]:
    _validate_class_payload(body)
    with repository.transaction():
        clazz = repository.create_class(
            school=body.school.strip(),
            grade=body.grade.strip(),
            major=body.major.strip(),
            logo=body.logo,
            teacher_id=current.user_id,
        )
    return serialize_class(clazz)


@router.put("/classes/{class_id}", summary="更新班级")
def update_class(
    class_id: str,
    body: ClassPayload,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
) -> dict[str, Any]:
    clazz = require_manage_class(repository, current, class_id)
    _validate_class_payload(body)
    new_school = body.school.strip()
    if new_school != clazz.school:
        for student in repository.list_students(class_id=class_id):
            if repository.student_id_exists_in_school(
                student.student_id or student.account,
                new_school,
                exclude_id=student.id,
            ):
                raise http_exception_for(
                    ErrorCode.DUPLICATE_STUDENT_ID,
                    message="变更学校后学号与其他班级冲突",
                )
    try:
        with repository.transaction():
            if repository.archive_exists_for_class(class_id):
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error_code": "CLASS_ARCHIVE_LOCKED",
                        "message": "班级存在作业归档，不能变更学校或班级信息",
                        "details": {},
                    },
                )
            repository.update_class_details(
                class_id,
                school=new_school,
                grade=body.grade.strip(),
                major=body.major.strip(),
                logo=body.logo,
            )
    except DatabaseConstraintConflict as error:
        raise http_exception_for(
            error.error_code,
            message="变更学校后学号与其他班级冲突",
        ) from error
    return serialize_class(clazz)


@router.delete("/classes/{class_id}", summary="删除班级")
def delete_class(
    class_id: str,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
) -> dict[str, str]:
    require_manage_class(repository, current, class_id)
    with repository.transaction():
        if repository.active_archive_exists_for_class(class_id):
            raise _archive_delete_required("班级存在作业归档，不能级联删除作业与归档")
        repository.delete_class(class_id)
    return {"status": "ok"}


@router.get("/classes/{class_id}/students", summary="班级学生列表")
def list_students(
    class_id: str,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
) -> list[dict[str, Any]]:
    require_manage_class(repository, current, class_id)
    return [serialize_student(s) for s in repository.list_students(class_id=class_id)]


@router.get("/students", summary="全部学生列表")
def list_all_students(
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
) -> list[dict[str, Any]]:
    teacher_id = current.user_id if current.role == "teacher" else None
    return [
        serialize_student(s)
        for s in repository.list_students(teacher_id=teacher_id)
    ]


@router.post("/classes/{class_id}/students", summary="创建学生")
def create_student(
    class_id: str,
    body: StudentPayload,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
) -> dict[str, Any]:
    clazz = require_manage_class(repository, current, class_id)
    error = _student_error(repository, body, clazz.school, require_password=True)
    if error is not None:
        _raise_student_error(error)
    if body.classId and body.classId.strip() != class_id:
        raise http_exception_for(
            ErrorCode.CLASS_NOT_FOUND,
            message="创建学生的班级参数不一致",
        )
    password_hash = hash_password(body.password)
    try:
        with repository.transaction():
            student = repository.create_user(
                role="student",
                account=body.studentId.strip(),
                name=body.name.strip(),
                email=body.email.strip() or None,
                password=password_hash,
                student_id=body.studentId.strip(),
                class_id=class_id,
            )
    except DatabaseConstraintConflict as error:
        raise http_exception_for(error.error_code) from error
    return serialize_student(student)


@router.put("/students/{student_id}", summary="更新学生")
def update_student(
    student_id: str,
    body: StudentPayload,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
) -> dict[str, Any]:
    student = repository.get_user(student_id)
    if student is None or student.role != "student":
        raise http_exception_for(ErrorCode.MISSING_REQUIRED_FIELD, message="学生不存在")
    if not student.class_id:
        raise http_exception_for(ErrorCode.CLASS_NOT_FOUND)
    require_manage_class(repository, current, student.class_id)
    target_class_id = (
        body.classId.strip()
        if body.classId is not None and body.classId.strip()
        else student.class_id
    )
    target_class = require_manage_class(repository, current, target_class_id)
    error = _student_error(
        repository,
        body,
        target_class.school,
        exclude_id=student_id,
        require_password=False,
    )
    if error is not None:
        _raise_student_error(error)
    password_hash = hash_password(body.password) if body.password != "" else None
    normalized_email = body.email.strip()
    email_changed = normalized_email.lower() != (student.email or "").strip().lower()
    try:
        with repository.transaction():
            repository.update_student(
                student_id,
                new_student_id=body.studentId.strip(),
                name=body.name.strip(),
                email=normalized_email or None,
                password=password_hash,
                class_id=target_class_id,
                email_verified=False if email_changed else None,
            )
    except DatabaseConstraintConflict as error:
        raise http_exception_for(error.error_code) from error
    return serialize_student(student)


@router.delete("/students/{student_id}", summary="删除学生")
def delete_student(
    student_id: str,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
) -> dict[str, str]:
    student = repository.get_user(student_id)
    if student is None or student.role != "student":
        raise http_exception_for(ErrorCode.MISSING_REQUIRED_FIELD, message="学生不存在")
    if not student.class_id:
        raise http_exception_for(ErrorCode.CLASS_NOT_FOUND)
    require_manage_class(repository, current, student.class_id)
    with repository.transaction():
        if _student_has_archive(repository, student_id):
            raise _archive_delete_required("该学生存在已归档作业提交，不能删除提交与回执")
        repository.delete_student(student_id)
    return {"status": "ok"}


@router.post(
    "/students/{student_id}/reset-password",
    response_model=ResetPasswordResponse,
    summary="管理员或教师重置学生密码",
)
def reset_student_password(
    student_id: str,
    body: ResetPasswordRequest,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
    auth_service: AuthService = Depends(get_auth_service),
    now: datetime = Depends(now_provider),
) -> ResetPasswordResponse:
    student = repository.get_user(student_id)
    if student is None or student.role != "student":
        raise http_exception_for(ErrorCode.MISSING_REQUIRED_FIELD, message="学生不存在")
    if not student.class_id:
        raise http_exception_for(ErrorCode.CLASS_NOT_FOUND)
    require_manage_class(repository, current, student.class_id)
    password_error = password_validation_error(body.newPassword)
    if password_error is not None:
        raise http_exception_for(
            ErrorCode.MISSING_REQUIRED_FIELD, message=password_error
        )
    password_hash = hash_password(body.newPassword)
    epoch_now = to_epoch_seconds(now)
    state = SharedAuthState(repository.session, secret_key=auth_service.secret_key)
    with repository.transaction():
        student.password = password_hash
        revoked = state.revoke_all_sessions(user_id=student.id, now=epoch_now)
    return ResetPasswordResponse(status="ok", revokedSessions=revoked)


@router.post(
    "/classes/{class_id}/students/batch",
    response_model=BatchResultResponse,
    summary="批量导入学生",
)
def batch_import_students(
    class_id: str,
    body: BatchStudentsRequest,
    current: CurrentUser = Depends(require_roles("admin", "teacher")),
    repository: Repository = Depends(get_repository),
) -> BatchResultResponse:
    clazz = require_manage_class(repository, current, class_id)
    if not body.records:
        raise http_exception_for(ErrorCode.EMPTY_BATCH)

    failures: list[BatchFailureModel] = []
    success = 0
    for index, rec in enumerate(body.records):
        row_id: int | str = rec.studentId.strip() if validate_required(rec.studentId) else index
        error = _student_error(
            repository, rec, clazz.school, require_password=True
        )
        if error is not None:
            failures.append(BatchFailureModel(row_id=row_id, reason=error))
            continue
        try:
            password_hash = hash_password(rec.password)
            with repository.transaction():
                repository.create_user(
                    role="student",
                    account=rec.studentId.strip(),
                    name=rec.name.strip(),
                    email=rec.email.strip() or None,
                    password=password_hash,
                    student_id=rec.studentId.strip(),
                    class_id=class_id,
                )
        except DatabaseConstraintConflict as error:
            failures.append(
                BatchFailureModel(row_id=row_id, reason=error.error_code.value)
            )
            continue
        except SQLAlchemyError:
            failures.append(BatchFailureModel(row_id=row_id, reason="保存失败"))
            continue
        success += 1
    return BatchResultResponse(
        success_count=success, failure_count=len(failures), failures=failures
    )
