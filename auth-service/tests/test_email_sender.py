"""Tests for `EmailSender` — no real SMTP server in this environment, so the
network call (`aiosmtplib.send`) is monkeypatched at the boundary, same
isolation shape as `InstagramGraphClient`'s Meta calls elsewhere.
"""

import pytest

from app.core.config import Settings
from app.services.email_sender import EmailSender
from sendlo_shared.exceptions import ExternalServiceException


def _make_sender() -> EmailSender:
    settings = Settings(
        SMTP_HOST="smtp.example.com", SMTP_PORT=587, SMTP_FROM_EMAIL="noreply@sendlo.app", SMTP_USE_TLS=True
    )
    return EmailSender(settings)


@pytest.mark.asyncio
async def test_send_otp_email_calls_aiosmtplib_with_expected_message(monkeypatch):
    sender = _make_sender()
    captured = {}

    async def fake_send(message, *, hostname, port, username, password, start_tls):
        captured["to"] = message["To"]
        captured["subject"] = message["Subject"]
        captured["body"] = message.get_content()
        captured["hostname"] = hostname

    monkeypatch.setattr("app.services.email_sender.aiosmtplib.send", fake_send)

    await sender.send_otp_email(to="fan@example.com", code="123456")

    assert captured["to"] == "fan@example.com"
    assert "123456" in captured["body"]
    assert captured["hostname"] == "smtp.example.com"


@pytest.mark.asyncio
async def test_send_security_notice_calls_aiosmtplib(monkeypatch):
    sender = _make_sender()
    captured = {}

    async def fake_send(message, **kwargs):
        captured["to"] = message["To"]
        captured["body"] = message.get_content()

    monkeypatch.setattr("app.services.email_sender.aiosmtplib.send", fake_send)

    await sender.send_security_notice(to="user@example.com", message="Your phone number was changed.")

    assert captured["to"] == "user@example.com"
    assert "phone number was changed" in captured["body"]


@pytest.mark.asyncio
async def test_smtp_failure_raises_external_service_exception(monkeypatch):
    import aiosmtplib

    sender = _make_sender()

    async def failing_send(message, **kwargs):
        raise aiosmtplib.SMTPConnectError("could not connect")

    monkeypatch.setattr("app.services.email_sender.aiosmtplib.send", failing_send)

    with pytest.raises(ExternalServiceException):
        await sender.send_otp_email(to="fan@example.com", code="123456")


# ----------------------------------------------------------------------
# Phase 0C Stage 4A, item B5a: the full recipient address must never appear
# in the failure log line — only a masked form, plus the diagnostics
# (error category, SMTP status) that make the log useful without it.
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_failed_log_masks_the_recipient_email(monkeypatch, caplog):
    import aiosmtplib

    sender = _make_sender()

    async def failing_send(message, **kwargs):
        raise aiosmtplib.SMTPConnectError("could not connect")

    monkeypatch.setattr("app.services.email_sender.aiosmtplib.send", failing_send)

    with caplog.at_level("WARNING", logger="auth-service.email_sender"):
        with pytest.raises(ExternalServiceException):
            await sender.send_otp_email(to="fan@example.com", code="123456")

    records = [r for r in caplog.records if r.getMessage() == "email_sender.send_failed"]
    assert len(records) == 1
    record = records[0]
    assert "fan@example.com" not in str(record.__dict__)
    assert record.to == "f***@example.com"
    assert record.error_type == "SMTPConnectError"


@pytest.mark.asyncio
async def test_send_failed_log_masks_the_email_even_for_recipient_refused(monkeypatch, caplog):
    """`SMTPRecipientRefused` carries the raw address as an attribute its
    default `str()` repr includes — this must not defeat the masking."""
    import aiosmtplib

    sender = _make_sender()

    async def failing_send(message, **kwargs):
        raise aiosmtplib.SMTPRecipientRefused(550, "no such user", "fan@example.com")

    monkeypatch.setattr("app.services.email_sender.aiosmtplib.send", failing_send)

    with caplog.at_level("WARNING", logger="auth-service.email_sender"):
        with pytest.raises(ExternalServiceException):
            await sender.send_otp_email(to="fan@example.com", code="123456")

    records = [r for r in caplog.records if r.getMessage() == "email_sender.send_failed"]
    assert len(records) == 1
    record = records[0]
    assert "fan@example.com" not in str(record.__dict__)
    assert record.to == "f***@example.com"
    assert record.error_type == "SMTPRecipientRefused"
    assert record.smtp_status == 550
