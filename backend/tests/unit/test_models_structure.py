"""ORM 模型结构冒烟测试（对齐当前多文件提交与作用域唯一性设计）。"""

from __future__ import annotations

import pytest
from sqlalchemy import UniqueConstraint, inspect

from app.db import create_all, create_db_engine
from app.models import Assignment, Class, Course, Submission, User


def _column_names(model: type) -> set[str]:
    return set(model.__table__.columns.keys())


def _foreign_key_pairs(model: type) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    for column in model.__table__.columns:
        for fk in column.foreign_keys:
            pairs.add((column.name, fk.target_fullname))
    return pairs


def _unique_constraint_columns(model: type) -> set[frozenset[str]]:
    return {
        frozenset(column.name for column in constraint.columns)
        for constraint in model.__table__.constraints
        if isinstance(constraint, UniqueConstraint)
    }


@pytest.mark.unit
def test_user_has_required_columns() -> None:
    expected = {"id", "role", "account", "email", "password", "student_id", "name", "class_id", "email_verified", "avatar"}
    assert expected <= _column_names(User)
    assert User.__tablename__ == "users"


@pytest.mark.unit
def test_class_has_required_columns() -> None:
    expected = {"id", "school", "grade", "major", "teacher_id", "logo", "created_at"}
    assert expected <= _column_names(Class)


@pytest.mark.unit
def test_course_has_required_columns() -> None:
    expected = {"id", "semester", "name", "class_id", "teacher_id", "created_at"}
    assert expected <= _column_names(Course)


@pytest.mark.unit
def test_assignment_has_required_columns() -> None:
    expected = {"id", "title", "content", "course_id", "allowed_extensions", "max_file_size_mb", "deadline"}
    assert expected <= _column_names(Assignment)


@pytest.mark.unit
def test_submission_supports_multiple_files_and_comment() -> None:
    expected = {"id", "student_id", "assignment_id", "files", "comment", "submitted_at"}
    assert expected <= _column_names(Submission)
    assert "file_name" not in _column_names(Submission)
    assert "storage_id" not in _column_names(Submission)
    assert Submission.__tablename__ == "submissions"


@pytest.mark.unit
def test_submission_unique_pair_exists() -> None:
    assert frozenset({"student_id", "assignment_id"}) in _unique_constraint_columns(Submission)


@pytest.mark.unit
def test_foreign_keys_exist() -> None:
    assert ("class_id", "classes.id") in _foreign_key_pairs(User)
    assert ("teacher_id", "users.id") in _foreign_key_pairs(Class)
    assert ("class_id", "classes.id") in _foreign_key_pairs(Course)
    assert ("teacher_id", "users.id") in _foreign_key_pairs(Course)
    assert ("course_id", "courses.id") in _foreign_key_pairs(Assignment)
    submission_fks = _foreign_key_pairs(Submission)
    assert ("student_id", "users.id") in submission_fks
    assert ("assignment_id", "assignments.id") in submission_fks


@pytest.mark.unit
def test_create_all_creates_all_five_tables() -> None:
    engine = create_db_engine()
    create_all(engine)
    table_names = set(inspect(engine).get_table_names())
    assert {"users", "classes", "courses", "assignments", "submissions"} <= table_names
