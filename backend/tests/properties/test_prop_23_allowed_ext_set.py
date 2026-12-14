"""Property 23：允许文件类型集合校验与归一化。

现行作业路由接受前端 token（带点扩展名或 ``*``），拒绝空集合和未支持类型；
``*`` 表示任意类型并归一化为单元素集合。
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from hypothesis import given, settings, strategies as st

from app.api.routes.assignments import _ALLOWED_FILE_TYPES, _normalize_file_types
from app.core.errors import ErrorCode

_ALLOWED_LIST = sorted(_ALLOWED_FILE_TYPES - {"*"})


def _code(call) -> str:
    with pytest.raises(HTTPException) as caught:
        call()
    return str(caught.value.detail["error_code"])


@pytest.mark.property
@settings(max_examples=100)
@given(values=st.lists(st.sampled_from(_ALLOWED_LIST), min_size=1, max_size=8, unique=True))
def test_nonempty_supported_types_pass_and_deduplicate(values: list[str]) -> None:
    result = _normalize_file_types(values + [values[0].upper()])
    assert result == list(dict.fromkeys(v.lower() for v in values))


@pytest.mark.property
@settings(max_examples=100)
@given(
    values=st.lists(st.sampled_from(_ALLOWED_LIST), min_size=1, max_size=5),
    extra=st.sampled_from([".exe", ".sh", ".bin", "script", ".not-supported", " "]),
)
def test_unsupported_type_is_rejected(values: list[str], extra: str) -> None:
    assert _code(lambda: _normalize_file_types([*values, extra])) == ErrorCode.EXTENSION_NOT_ALLOWED.value


def test_empty_set_and_wildcard_boundaries() -> None:
    assert _code(lambda: _normalize_file_types([])) == ErrorCode.NO_EXTENSION_SELECTED.value
    assert _normalize_file_types([".pdf", "*"]) == ["*"]
