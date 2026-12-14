"""Property 18：批量账号创建逐条处理，有效行创建、无效行带行号返回原因。"""

from __future__ import annotations

import pytest
from hypothesis import given, settings, strategies as st

from app.api.deps import CurrentUser
from app.api.routes.users import BatchCreateRequest, UserPayload, batch_create_users
from app.core.errors import ErrorCode
from tests.support import fresh_repository

_MAX_RECORDS = 4
_valid_roles = st.sampled_from(["admin", "teacher"])


@st.composite
def _batch_plans(draw: st.DrawFn) -> tuple[list[UserPayload], list[str], list[tuple[int, str]]]:
    n = draw(st.integers(min_value=1, max_value=_MAX_RECORDS))
    records: list[UserPayload] = []
    created: list[str] = []
    failures: list[tuple[int, str]] = []
    for index in range(n):
        kind = draw(st.sampled_from(["valid", "missing", "bad_role", "bad_email", "short_password", "duplicate"]))
        if kind == "valid":
            account = f"valid-{index}"
            records.append(
                UserPayload(
                    role=draw(_valid_roles),
                    account=account,
                    name="有效用户",
                    email=f"valid{index}@example.com",
                    password="valid-pass",
                )
            )
            created.append(account)
        elif kind == "missing":
            records.append(
                UserPayload(
                    role="teacher",
                    account=" ",
                    name="缺失账号",
                    email=f"missing{index}@example.com",
                    password="valid-pass",
                )
            )
            failures.append((index, ErrorCode.MISSING_REQUIRED_FIELD.value))
        elif kind == "bad_role":
            records.append(
                UserPayload(
                    role="root",
                    account=f"bad-role-{index}",
                    name="非法角色",
                    email=f"role{index}@example.com",
                    password="valid-pass",
                )
            )
            failures.append((index, ErrorCode.INVALID_ROLE.value))
        elif kind == "bad_email":
            records.append(
                UserPayload(
                    role="teacher",
                    account=f"bad-email-{index}",
                    name="非法邮箱",
                    email="not-an-email",
                    password="valid-pass",
                )
            )
            failures.append((index, ErrorCode.INVALID_EMAIL_FORMAT.value))
        elif kind == "short_password":
            records.append(
                UserPayload(
                    role="teacher",
                    account=f"short-{index}",
                    name="短密码",
                    email=f"short{index}@example.com",
                    password="123",
                )
            )
            failures.append((index, "密码至少 6 位"))
        elif created:
            records.append(
                UserPayload(
                    role="teacher",
                    account=created[0],
                    name="重复账号",
                    email=f"duplicate{index}@example.com",
                    password="valid-pass",
                )
            )
            failures.append((index, ErrorCode.DUPLICATE_ACCOUNT.value))
        else:
            records.append(
                UserPayload(
                    role="teacher",
                    account=f"fallback-{index}",
                    name="非法邮箱",
                    email="bad",
                    password="valid-pass",
                )
            )
            failures.append((index, ErrorCode.INVALID_EMAIL_FORMAT.value))
    return records, created, failures


@pytest.mark.property
@settings(max_examples=100)
@given(plan=_batch_plans())
def test_batch_create_processes_all_valid_records(
    plan: tuple[list[UserPayload], list[str], list[tuple[int, str]]],
) -> None:
    records, expected_created, expected_failures = plan
    with fresh_repository() as repo:
        admin = CurrentUser(role="admin", account="admin", user_id="admin-id")
        result = batch_create_users(BatchCreateRequest(records=records), admin, repo)

        assert result.success_count == len(expected_created)
        assert result.failure_count == len(expected_failures)
        assert [(f.row_id, f.reason) for f in result.failures] == expected_failures
        assert result.success_count + result.failure_count == len(records)
        for account in expected_created:
            assert repo.get_user_by_account(account) is not None
