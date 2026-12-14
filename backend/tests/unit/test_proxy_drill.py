"""Pure regression tests for the isolated Nginx/HTTPS drill tool.

These tests never start Docker, Uvicorn, or a network client.  They pin the
important properties that make the later real run meaningful: the copied real
Nginx file changes only its upstream address, the TLS front door does not become
the first 600 MiB body limit, and synthetic uploads remain streaming.
"""

from __future__ import annotations

import difflib
import hashlib
import io
from pathlib import Path

from tools.proxy_drill import (
    NGINX_LIMIT_BYTES,
    NGINX_VALID_FILE_BYTES,
    SyntheticFile,
    _replace_upstream_only,
    _synthetic_sha256,
    _tls_wrapper_config,
)


def test_nginx_render_changes_only_upstream_without_touching_real_file() -> None:
    source_path = Path(__file__).resolve().parents[3] / "frontend" / "nginx.conf"
    original = source_path.read_text(encoding="utf-8")
    rendered = _replace_upstream_only(original, "host.docker.internal:49152")

    assert "server backend:8000;" in original
    assert "server backend:8000;" not in rendered
    assert "server host.docker.internal:49152;" in rendered
    changed = [
        line
        for line in difflib.ndiff(original.splitlines(), rendered.splitlines())
        if line.startswith(("- ", "+ "))
    ]
    assert changed == [
        "-     server backend:8000;",
        "+     server host.docker.internal:49152;",
    ]


def test_tls_wrapper_does_not_preempt_real_proxy_body_limit() -> None:
    wrapper = _tls_wrapper_config()

    assert "listen 8443 ssl;" in wrapper
    assert "client_max_body_size 0;" in wrapper
    assert "proxy_request_buffering off;" in wrapper
    assert "proxy_buffering off;" in wrapper
    assert "subjectAltName" not in wrapper


def test_boundary_fixture_is_on_both_sides_after_multipart_overhead() -> None:
    assert NGINX_VALID_FILE_BYTES < NGINX_LIMIT_BYTES
    assert NGINX_LIMIT_BYTES - NGINX_VALID_FILE_BYTES == 64 * 1024
    assert NGINX_LIMIT_BYTES == 600 * 1024 * 1024


def test_synthetic_file_streams_repeated_block_without_buffering_whole_payload() -> None:
    block = bytes(range(32))
    source = SyntheticFile(103, block)
    digest = hashlib.sha256()

    chunks = []
    while True:
        chunk = source.read(17)
        if not chunk:
            break
        assert len(chunk) <= 17
        chunks.append(chunk)
        digest.update(chunk)

    payload = b"".join(chunks)
    assert len(payload) == 103
    assert payload == (block * 4)[:103]
    assert digest.hexdigest() == _synthetic_sha256(103, block)
    assert source.tell() == 103

    source.seek(0)
    assert source.read(0) == b""
    source.seek(0, io.SEEK_END)
    assert source.read() == b""


def test_synthetic_sha_is_exact_for_non_block_multiple() -> None:
    block = b"abcdef0123456789"
    size = len(block) * 3 + 7
    expected = hashlib.sha256((block * 4)[:size]).hexdigest()
    assert _synthetic_sha256(size, block) == expected
