"""Property 27：提交文件名扩展名校验不区分大小写。"""

from __future__ import annotations

import string

import pytest
from hypothesis import given, settings, strategies as st

from app.services.transfer_service import _extension_allowed

_base = st.text(
    alphabet=string.ascii_letters + string.digits + "_-",
    min_size=1,
    max_size=24,
)
_allowed_without_dot = ["md", "pdf", "docx", "xlsx", "jpg", "zip", "txt", "py", "cpp"]


@st.composite
def _cased_ext(draw: st.DrawFn) -> str:
    ext = draw(st.sampled_from(_allowed_without_dot))
    return "".join(ch.upper() if draw(st.booleans()) else ch for ch in ext)


@pytest.mark.property
@settings(max_examples=100)
@given(base=_base, ext=_cased_ext())
def test_allowed_extension_passes_regardless_of_case(base: str, ext: str) -> None:
    assert _extension_allowed(f"{base}.{ext}", [f".{ext.lower()}"]) is True


@pytest.mark.property
@settings(max_examples=100)
@given(base=_base)
def test_disallowed_extension_and_wildcard(base: str) -> None:
    assert _extension_allowed(f"{base}.EXE", [".pdf", ".zip"]) is False
    assert _extension_allowed(f"{base}.EXE", ["*"]) is True
