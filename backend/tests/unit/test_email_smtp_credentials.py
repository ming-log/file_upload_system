"""SMTP credential negotiation tests without opening a network connection."""

from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Any

import pytest

from app.adapters.email_service import EmailService


class _AiosmtplibSend:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, _message: Any, **kwargs: Any) -> None:
        self.calls.append(kwargs)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_blank_credentials_are_omitted_so_aiosmtplib_does_not_attempt_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SMTP_USERNAME", raising=False)
    monkeypatch.delenv("SMTP_PASSWORD", raising=False)
    fake = _AiosmtplibSend()
    monkeypatch.setitem(sys.modules, "aiosmtplib", SimpleNamespace(send=fake))
    service = EmailService(
        smtp_host="smtp-capture.invalid",
        smtp_port=587,
        smtp_username="",
        smtp_password="",
        smtp_tls_mode="starttls",
        smtp_allow_invalid_certs=False,
        sender_address="no-reply@drill.invalid",
    )

    await service._smtp_send("student@drill.invalid", "synthetic body")

    assert service.smtp_username is None
    assert service.smtp_password is None
    assert len(fake.calls) == 1
    sent = fake.calls[0]
    assert "username" not in sent
    assert "password" not in sent
    assert sent["start_tls"] is True
    assert sent["validate_certs"] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_complete_configured_credential_pair_is_forwarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _AiosmtplibSend()
    monkeypatch.setitem(sys.modules, "aiosmtplib", SimpleNamespace(send=fake))
    service = EmailService(
        smtp_host="smtp-capture.invalid",
        smtp_port=587,
        smtp_username="drill-local-user",
        smtp_password=" synthetic-secret ",
        smtp_tls_mode="starttls",
        smtp_allow_invalid_certs=False,
        sender_address="no-reply@drill.invalid",
    )

    await service._smtp_send("student@drill.invalid", "synthetic body")

    sent = fake.calls[0]
    assert sent["username"] == "drill-local-user"
    assert sent["password"] == " synthetic-secret "
    assert sent["start_tls"] is True
    assert sent["validate_certs"] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_incomplete_or_whitespace_credentials_do_not_attempt_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _AiosmtplibSend()
    monkeypatch.setitem(sys.modules, "aiosmtplib", SimpleNamespace(send=fake))
    service = EmailService(
        smtp_host="smtp-capture.invalid",
        smtp_port=587,
        smtp_username="drill-local-user",
        smtp_password="   ",
        smtp_tls_mode="starttls",
        smtp_allow_invalid_certs=False,
        sender_address="no-reply@drill.invalid",
    )

    await service._smtp_send("student@drill.invalid", "synthetic body")

    sent = fake.calls[0]
    assert "username" not in sent
    assert "password" not in sent


@pytest.mark.unit
def test_environment_blank_values_are_normalized_to_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SMTP_USERNAME", "")
    monkeypatch.setenv("SMTP_PASSWORD", "  ")
    service = EmailService(
        smtp_host="smtp-capture.invalid",
        smtp_port=587,
        smtp_tls_mode="starttls",
    )

    assert service.smtp_username is None
    assert service.smtp_password is None
