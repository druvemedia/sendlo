"""Tests for `WhatsAppClient` against a mocked HTTP transport (`respx`), not
real Meta servers — there is no live WhatsApp Business Account/System User
token available in this environment. Verifies the client builds the request
Meta's documented Cloud API contract expects, classifies credential errors
correctly, and never leaks raw upstream response bodies into a raised
exception's message (same sanitization proof pattern used for
gmb-service's `google_client.py`/instagram-service's `graph_client.py`).
"""

import httpx
import pytest
import respx

from app.core.config import Settings
from app.services.whatsapp_client import WhatsAppClient, WhatsAppCredentialsInvalidError
from sendlo_shared.exceptions import ExternalServiceException

_BASE_URL = "https://graph.facebook.com/v21.0"
_PHONE_NUMBER_ID = "123456789"
_URL = f"{_BASE_URL}/{_PHONE_NUMBER_ID}"


def _make_client() -> WhatsAppClient:
    settings = Settings(WHATSAPP_GRAPH_API_BASE_URL=_BASE_URL)
    return WhatsAppClient(settings)


@pytest.mark.asyncio
@respx.mock
async def test_get_phone_number_details_builds_expected_request():
    route = respx.get(_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "verified_name": "Fake Business",
                "display_phone_number": "+1 555-010-0000",
                "quality_rating": "GREEN",
            },
        )
    )
    client = _make_client()

    result = await client.get_phone_number_details(access_token="fake-token", phone_number_id=_PHONE_NUMBER_ID)

    assert result["verified_name"] == "Fake Business"
    assert result["display_phone_number"] == "+1 555-010-0000"
    request = route.calls.last.request
    assert request.headers["Authorization"] == "Bearer fake-token"
    assert "fields=verified_name" in str(request.url)
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_get_phone_number_details_401_raises_credentials_invalid():
    respx.get(_URL).mock(
        return_value=httpx.Response(401, json={"error": {"code": 190, "message": "Invalid OAuth access token"}})
    )
    client = _make_client()

    with pytest.raises(WhatsAppCredentialsInvalidError):
        await client.get_phone_number_details(access_token="bad-token", phone_number_id=_PHONE_NUMBER_ID)
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_get_phone_number_details_403_raises_credentials_invalid():
    respx.get(_URL).mock(
        return_value=httpx.Response(403, json={"error": {"code": 10, "message": "Permission denied"}})
    )
    client = _make_client()

    with pytest.raises(WhatsAppCredentialsInvalidError):
        await client.get_phone_number_details(access_token="fake-token", phone_number_id=_PHONE_NUMBER_ID)
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_get_phone_number_details_404_raises_generic_external_service_exception():
    respx.get(_URL).mock(
        return_value=httpx.Response(404, json={"error": {"code": 100, "message": "Unsupported get request"}})
    )
    client = _make_client()

    with pytest.raises(ExternalServiceException) as exc_info:
        await client.get_phone_number_details(access_token="fake-token", phone_number_id=_PHONE_NUMBER_ID)
    assert not isinstance(exc_info.value, WhatsAppCredentialsInvalidError)
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_get_phone_number_details_transport_error_raises_external_service_exception():
    respx.get(_URL).mock(side_effect=httpx.ConnectTimeout("connect timed out"))
    client = _make_client()

    with pytest.raises(ExternalServiceException):
        await client.get_phone_number_details(access_token="fake-token", phone_number_id=_PHONE_NUMBER_ID)
    await client.close()


# ----------------------------------------------------------------------
# Raised exception messages must carry only Meta's documented
# error.code/error.message fields (truncated), never the full raw response
# body — same proven pattern as Phase 0C's sanitization fixes.
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_401_message_is_sanitized_not_the_raw_body():
    huge_raw_body = {
        "error": {
            "code": 190,
            "message": "Invalid OAuth access token",
            "extra_noise": "x" * 5000,
        }
    }
    respx.get(_URL).mock(return_value=httpx.Response(401, json=huge_raw_body))
    client = _make_client()

    with pytest.raises(WhatsAppCredentialsInvalidError) as exc_info:
        await client.get_phone_number_details(access_token="bad-token", phone_number_id=_PHONE_NUMBER_ID)
    await client.close()

    message = str(exc_info.value)
    assert "Invalid OAuth access token" in message
    assert "190" in message
    assert "x" * 5000 not in message
    assert len(message) < 500


@pytest.mark.asyncio
@respx.mock
async def test_404_message_is_sanitized_not_the_raw_body():
    huge_raw_body = {
        "error": {
            "code": 100,
            "message": "Unsupported get request",
            "extra_noise": "x" * 5000,
        }
    }
    respx.get(_URL).mock(return_value=httpx.Response(404, json=huge_raw_body))
    client = _make_client()

    with pytest.raises(ExternalServiceException) as exc_info:
        await client.get_phone_number_details(access_token="fake-token", phone_number_id=_PHONE_NUMBER_ID)
    await client.close()

    message = str(exc_info.value)
    assert "Unsupported get request" in message
    assert "100" in message
    assert "x" * 5000 not in message
    assert len(message) < 500
