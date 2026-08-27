"""Tests for `SmsSender` against a mocked HTTP transport (`respx`), not the
real MSG91 API — no live account reachable from this environment.
"""

import httpx
import pytest
import respx

from app.core.config import Settings
from app.services.sms_sender import SmsSender
from sendlo_shared.exceptions import ExternalServiceException


def _make_sender() -> SmsSender:
    settings = Settings(
        MSG91_API_KEY="test-api-key", MSG91_SENDER_ID="SENDLO", MSG91_TEMPLATE_ID="test-template"
    )
    return SmsSender(settings)


@pytest.mark.asyncio
@respx.mock
async def test_send_otp_sms_strips_leading_plus_and_sends_our_code():
    route = respx.post("https://control.msg91.com/api/v5/otp").mock(
        return_value=httpx.Response(200, json={"type": "success"})
    )
    sender = _make_sender()

    await sender.send_otp_sms(phone="+919876543210", code="654321")

    request = route.calls.last.request
    assert request.url.params["mobile"] == "919876543210"
    assert request.url.params["otp"] == "654321"
    assert request.headers["authkey"] == "test-api-key"
    await sender.close()


@pytest.mark.asyncio
@respx.mock
async def test_msg91_error_raises_external_service_exception():
    respx.post("https://control.msg91.com/api/v5/otp").mock(
        return_value=httpx.Response(400, json={"type": "error", "message": "invalid mobile number"})
    )
    sender = _make_sender()

    with pytest.raises(ExternalServiceException):
        await sender.send_otp_sms(phone="+919876543210", code="654321")
    await sender.close()


# ----------------------------------------------------------------------
# Phase 0C Stage 3, item 1: the full phone number must never appear in the
# failure log line — only a masked form, plus the diagnostics (status code)
# that make the log useful without it.
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_http_error_log_masks_the_phone_number(caplog):
    respx.post("https://control.msg91.com/api/v5/otp").mock(
        return_value=httpx.Response(400, json={"type": "error", "message": "invalid mobile number"})
    )
    sender = _make_sender()

    with caplog.at_level("WARNING", logger="auth-service.sms_sender"):
        with pytest.raises(ExternalServiceException):
            await sender.send_otp_sms(phone="+919876543210", code="654321")
    await sender.close()

    records = [r for r in caplog.records if r.getMessage() == "sms_sender.http_error"]
    assert len(records) == 1
    record = records[0]
    assert "+919876543210" not in str(record.__dict__)
    assert record.phone == "+91********10"
    assert record.status_code == 400


@pytest.mark.asyncio
@respx.mock
async def test_http_error_message_is_sanitized_not_the_raw_body():
    """Phase 0C Stage 4A, item B5b: the exception message must carry
    MSG91's documented type/message fields and the HTTP status, never the
    full raw response body."""
    huge_raw_body = {
        "type": "error",
        "message": "invalid mobile number",
        # Stands in for "whatever else a real error response might
        # contain" — must not leak through.
        "extra_noise": "x" * 5000,
    }
    respx.post("https://control.msg91.com/api/v5/otp").mock(return_value=httpx.Response(400, json=huge_raw_body))
    sender = _make_sender()

    with pytest.raises(ExternalServiceException) as excinfo:
        await sender.send_otp_sms(phone="+919876543210", code="654321")
    await sender.close()

    message = str(excinfo.value)
    assert "error" in message
    assert "invalid mobile number" in message
    assert "400" in message
    assert "x" * 5000 not in message
    assert len(message) < 500


@pytest.mark.asyncio
async def test_transport_error_log_masks_the_phone_number(monkeypatch, caplog):
    sender = _make_sender()

    async def failing_post(*args, **kwargs):
        raise httpx.ConnectTimeout("timed out")

    monkeypatch.setattr(sender._http, "post", failing_post)

    with caplog.at_level("WARNING", logger="auth-service.sms_sender"):
        with pytest.raises(ExternalServiceException):
            await sender.send_otp_sms(phone="+919876543210", code="654321")
    await sender.close()

    records = [r for r in caplog.records if r.getMessage() == "sms_sender.transport_error"]
    assert len(records) == 1
    record = records[0]
    assert "+919876543210" not in str(record.__dict__)
    assert record.phone == "+91********10"
    assert record.error_type == "ConnectTimeout"
