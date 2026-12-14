"""Property 13：字段长度校验边界。

当前路由使用：班级字段 50、课程学期 64、课程名 50、作业标题 100 字符。
纯函数 ``validate_length`` 的定义仍为 ``len(value) <= max_len``。
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings, strategies as st

from app.core.validators import validate_length

FIELD_MAX_LENGTHS = [50, 64, 100]


@pytest.mark.property
@settings(max_examples=100)
@given(
    value=st.text(max_size=130),
    max_len=st.one_of(st.sampled_from(FIELD_MAX_LENGTHS), st.integers(0, 130)),
)
def test_validate_length_iff_within_limit(value: str, max_len: int) -> None:
    assert validate_length(value, max_len) == (len(value) <= max_len)


@pytest.mark.property
@settings(max_examples=100)
@given(
    max_len=st.sampled_from(FIELD_MAX_LENGTHS),
    fill_char=st.characters(min_codepoint=33, max_codepoint=126),
)
def test_validate_length_boundary(max_len: int, fill_char: str) -> None:
    assert validate_length(fill_char * max_len, max_len) is True
    assert validate_length(fill_char * (max_len + 1), max_len) is False
    assert validate_length(fill_char * (max_len - 1), max_len) is True
