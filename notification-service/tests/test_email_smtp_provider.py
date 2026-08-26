"""Tests for `SmtpEmailProvider` — no real SMTP server in this environment,
so the network call (`aiosmtplib.send`) is monkeypatched at the boundary,
same isolation shape as auth-service's own `test_email_sender.py`. Also
pins the permanent-vs-transient failure classification `DeliveryDispatchService`
relies on for its retry/backoff decision (plan §13).
"""

import pytest

from app.core.config import Settings
from app.providers.email_smtp import SmtpEmailProvider


def _make_provider() -> SmtpEmailProvider:
    settings = Settings(
        SMTP_HOST="smtp.example.com", SMTP_PORT=587, SMTP_FROM_EMAIL="notifications@sendlo.app", SMTP_USE_TLS=True
    )
    return SmtpEmailProvider(settings)


def test_is_configured_reflects_settings():
    """Explicit empty `SMTP_HOST`/`SMTP_FROM_EMAIL` (not a bare `Settings()`
    — this service's real `.env` already sets both for dev SMTP use, so a
    bare `Settings()` would read those and is_configured() would be True)."""
    unconfigured = Settings(SMTP_HOST="", SMTP_FROM_EMAIL="")
    assert SmtpEmailProvider(unconfigured).is_configured() is False
    assert _make_provider().is_configured() is True


@pytest.mark.asyncio
async def test_send_success_returns_provider_result(monkeypatch):
    provider = _make_provider()
    captured = {}

    async def fake_send(message, *, hostname, port, username, password, start_tls):
        captured["to"] = message["To"]
        captured["subject"] = message["Subject"]
        captured["text"] = message.get_body(preferencelist=("plain",)).get_content()
        captured["html"] = message.get_body(preferencelist=("html",)).get_content()

    monkeypatch.setattr("app.providers.email_smtp.aiosmtplib.send", fake_send)

    result = await provider.send(to="fan@example.com", subject="Hi", html_body="<p>hi</p>", text_body="hi")

    assert result.success is True
    assert result.error is None
    assert captured["to"] == "fan@example.com"
    assert captured["subject"] == "Hi"
    assert "hi" in captured["text"]
    assert "<p>hi</p>" in captured["html"]


@pytest.mark.asyncio
async def test_recipient_refused_is_permanent_not_retryable(monkeypatch):
    import aiosmtplib

    provider = _make_provider()

    async def failing_send(message, **kwargs):
        raise aiosmtplib.SMTPRecipientsRefused({"fan@example.com": (550, b"no such user")})

    monkeypatch.setattr("app.providers.email_smtp.aiosmtplib.send", failing_send)

    result = await provider.send(to="fan@example.com", subject="Hi", html_body="<p>hi</p>", text_body="hi")

    assert result.success is False
    assert result.retryable is False


@pytest.mark.asyncio
async def test_authentication_error_is_permanent_not_retryable(monkeypatch):
    import aiosmtplib

    provider = _make_provider()

    async def failing_send(message, **kwargs):
        raise aiosmtplib.SMTPAuthenticationError(535, "bad credentials")

    monkeypatch.setattr("app.providers.email_smtp.aiosmtplib.send", failing_send)

    result = await provider.send(to="fan@example.com", subject="Hi", html_body="<p>hi</p>", text_body="hi")

    assert result.success is False
    assert result.retryable is False


@pytest.mark.asyncio
async def test_connect_error_is_transient_and_retryable(monkeypatch):
    import aiosmtplib

    provider = _make_provider()

    async def failing_send(message, **kwargs):
        raise aiosmtplib.SMTPConnectError("could not connect")

    monkeypatch.setattr("app.providers.email_smtp.aiosmtplib.send", failing_send)

    result = await provider.send(to="fan@example.com", subject="Hi", html_body="<p>hi</p>", text_body="hi")

    assert result.success is False
    assert result.retryable is True


# ----------------------------------------------------------------------
# Phase 0C Stage 3, item 1: the full recipient address must never appear
# in the failure log line — only a masked form, plus the diagnostics
# (error category, SMTP status) that make the log useful without it.
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_permanent_failure_log_masks_the_recipient_email(monkeypatch, caplog):
    import aiosmtplib

    provider = _make_provider()

    async def failing_send(message, **kwargs):
        raise aiosmtplib.SMTPRecipientRefused(550, "no such user", "fan@example.com")

    monkeypatch.setattr("app.providers.email_smtp.aiosmtplib.send", failing_send)

    with caplog.at_level("WARNING", logger="notification-service.email_smtp_provider"):
        result = await provider.send(to="fan@example.com", subject="Hi", html_body="<p>hi</p>", text_body="hi")

    assert result.success is False
    records = [r for r in caplog.records if r.getMessage() == "email_smtp_provider.permanent_failure"]
    assert len(records) == 1
    record = records[0]
    assert "fan@example.com" not in str(record.__dict__)
    assert record.to == "f***@example.com"
    assert record.error_type == "SMTPRecipientRefused"
    assert record.smtp_status == 550


@pytest.mark.asyncio
async def test_transient_failure_log_masks_the_recipient_email(monkeypatch, caplog):
    import aiosmtplib

    provider = _make_provider()

    async def failing_send(message, **kwargs):
        raise aiosmtplib.SMTPConnectError("could not connect")

    monkeypatch.setattr("app.providers.email_smtp.aiosmtplib.send", failing_send)

    with caplog.at_level("WARNING", logger="notification-service.email_smtp_provider"):
        await provider.send(to="fan@example.com", subject="Hi", html_body="<p>hi</p>", text_body="hi")

    records = [r for r in caplog.records if r.getMessage() == "email_smtp_provider.transient_failure"]
    assert len(records) == 1
    record = records[0]
    assert "fan@example.com" not in str(record.__dict__)
    assert record.to == "f***@example.com"
    assert record.error_type == "SMTPConnectError"
