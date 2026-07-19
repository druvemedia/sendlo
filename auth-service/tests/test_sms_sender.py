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
