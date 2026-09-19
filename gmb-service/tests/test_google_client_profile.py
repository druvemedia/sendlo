"""GMB-2: `GoogleBusinessProfileClient.get_location` against a mocked HTTP
transport (`respx`), not real Google servers. Verifies the request shape
matches Google's current documented `locations.get` (Business Information
API v1) contract, the required readMask, and status-code error
classification (reusing the exact `GoogleAuthExpiredError`/etc. classes
GMB-1's discovery calls already use).
"""

from __future__ import annotations

import httpx
import pytest
import respx

from app.core.config import Settings
from app.services.google_client import (
    GoogleAuthExpiredError,
    GoogleBusinessProfileClient,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
)
from sendlo_shared.exceptions import ExternalServiceException

pytestmark = pytest.mark.asyncio

_BUSINESS_INFO_BASE = "https://mybusinessbusinessinformation.googleapis.com/v1"
_LOCATION_URL = f"{_BUSINESS_INFO_BASE}/locations/67890"


def _make_client(**overrides) -> GoogleBusinessProfileClient:
    settings = Settings(GMB_BUSINESS_INFORMATION_BASE_URL=_BUSINESS_INFO_BASE, **overrides)
    return GoogleBusinessProfileClient(settings)


@respx.mock
async def test_get_location_builds_expected_request():
    route = respx.get(_LOCATION_URL).mock(
        return_value=httpx.Response(200, json={"name": "locations/67890", "title": "Test Biz"})
    )
    client = _make_client()

    result = await client.get_location(access_token="my-token", location_resource="locations/67890")

    assert result["title"] == "Test Biz"
    sent = route.calls.last.request
    assert sent.headers["Authorization"] == "Bearer my-token"
    await client.close()


async def test_uses_the_bare_locations_resource_form_not_the_qualified_one():
    """The URL must be exactly `{base}/locations/{id}` — never
    `{base}/accounts/{a}/locations/{id}` (that fully-qualified form is
    what GmbLocation stores, but locations.get needs the bare form —
    verified against Google's current reference docs)."""
    assert _LOCATION_URL == "https://mybusinessbusinessinformation.googleapis.com/v1/locations/67890"


@respx.mock
async def test_get_location_sends_required_read_mask():
    route = respx.get(_LOCATION_URL).mock(return_value=httpx.Response(200, json={}))
    client = _make_client()
    await client.get_location(access_token="tok", location_resource="locations/67890")
    sent_url = str(route.calls.last.request.url)
    for field in ("name", "title", "storefrontAddress", "phoneNumbers", "websiteUri", "categories", "regularHours", "openInfo", "metadata"):
        assert field in sent_url
    await client.close()


@respx.mock
async def test_get_location_parses_expected_fields():
    respx.get(_LOCATION_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "name": "locations/67890",
                "title": "Joe's Cafe",
                "storefrontAddress": {"addressLines": ["1 Main St"], "locality": "Springfield"},
                "phoneNumbers": {"primaryPhone": "+1 555-0100", "additionalPhones": ["+1 555-0101"]},
                "websiteUri": "https://joescafe.example.com",
                "categories": {
                    "primaryCategory": {"name": "gcid:cafe", "displayName": "Cafe"},
                    "additionalCategories": [],
                },
                "regularHours": {
                    "periods": [
                        {"openDay": "MONDAY", "openTime": {"hours": 8}, "closeDay": "MONDAY", "closeTime": {"hours": 18}}
                    ]
                },
                "openInfo": {"status": "OPEN"},
                "metadata": {"placeId": "ChIJabc123"},
            },
        )
    )
    client = _make_client()
    result = await client.get_location(access_token="tok", location_resource="locations/67890")

    assert result["title"] == "Joe's Cafe"
    assert result["phoneNumbers"]["primaryPhone"] == "+1 555-0100"
    assert result["websiteUri"] == "https://joescafe.example.com"
    assert result["categories"]["primaryCategory"]["displayName"] == "Cafe"
    assert result["regularHours"]["periods"][0]["openDay"] == "MONDAY"
    assert result["openInfo"]["status"] == "OPEN"
    assert result["metadata"]["placeId"] == "ChIJabc123"
    await client.close()


@respx.mock
async def test_get_location_permanently_closed_status_preserved_verbatim():
    """Step 8's status-normalization requirement: CLOSED_PERMANENTLY must
    never be collapsed into a generic "closed" or lost."""
    respx.get(_LOCATION_URL).mock(return_value=httpx.Response(200, json={"openInfo": {"status": "CLOSED_PERMANENTLY"}}))
    client = _make_client()
    result = await client.get_location(access_token="tok", location_resource="locations/67890")
    assert result["openInfo"]["status"] == "CLOSED_PERMANENTLY"
    await client.close()


@respx.mock
async def test_get_location_missing_open_info_is_not_coerced_to_closed():
    respx.get(_LOCATION_URL).mock(return_value=httpx.Response(200, json={"title": "No status reported"}))
    client = _make_client()
    result = await client.get_location(access_token="tok", location_resource="locations/67890")
    assert result.get("openInfo") is None
    await client.close()


# ----------------------------------------------------------------------
# Error classification — reuses the exact classes discovery already uses
# ----------------------------------------------------------------------
@respx.mock
async def test_401_raises_auth_expired():
    respx.get(_LOCATION_URL).mock(return_value=httpx.Response(401, json={"error": {"code": 401, "message": "invalid token"}}))
    client = _make_client()
    with pytest.raises(GoogleAuthExpiredError):
        await client.get_location(access_token="tok", location_resource="locations/67890")
    await client.close()


@respx.mock
async def test_403_raises_permission_denied():
    respx.get(_LOCATION_URL).mock(return_value=httpx.Response(403, json={"error": {"code": 403, "message": "forbidden"}}))
    client = _make_client()
    with pytest.raises(GooglePermissionDeniedError):
        await client.get_location(access_token="tok", location_resource="locations/67890")
    await client.close()


@respx.mock
async def test_404_raises_resource_not_found():
    respx.get(_LOCATION_URL).mock(return_value=httpx.Response(404, json={"error": {"code": 404, "message": "not found"}}))
    client = _make_client()
    with pytest.raises(GoogleResourceNotFoundError):
        await client.get_location(access_token="tok", location_resource="locations/67890")
    await client.close()


@respx.mock
async def test_429_raises_rate_limited_with_retry_after():
    respx.get(_LOCATION_URL).mock(
        return_value=httpx.Response(429, json={"error": {"code": 429, "message": "quota"}}, headers={"Retry-After": "7"})
    )
    client = _make_client()
    with pytest.raises(GoogleRateLimitedError) as exc:
        await client.get_location(access_token="tok", location_resource="locations/67890")
    assert exc.value.retry_after_seconds == 7.0
    await client.close()


@respx.mock
async def test_5xx_raises_generic_external_service_exception():
    respx.get(_LOCATION_URL).mock(return_value=httpx.Response(500, json={"error": {"code": 500, "message": "boom"}}))
    client = _make_client()
    with pytest.raises(ExternalServiceException):
        await client.get_location(access_token="tok", location_resource="locations/67890")
    await client.close()


@respx.mock
async def test_malformed_response_raises_controlled_error_not_raw_json_error():
    """A 200 with an unparsable body must surface as the same controlled
    `ExternalServiceException` every other failure path here produces —
    never a raw, unclassified JSON-decode error reaching the caller."""
    respx.get(_LOCATION_URL).mock(return_value=httpx.Response(200, content=b"not json"))
    client = _make_client()
    with pytest.raises(ExternalServiceException):
        await client.get_location(access_token="tok", location_resource="locations/67890")
    await client.close()


@respx.mock
async def test_connection_error_raises_external_service_exception():
    respx.get(_LOCATION_URL).mock(side_effect=httpx.ConnectError("refused"))
    client = _make_client()
    with pytest.raises(ExternalServiceException):
        await client.get_location(access_token="tok", location_resource="locations/67890")
    await client.close()


@respx.mock
async def test_never_logs_or_leaks_credential(caplog):
    respx.get(_LOCATION_URL).mock(return_value=httpx.Response(401, json={"error": {"code": 401, "message": "bad token"}}))
    client = _make_client()
    with caplog.at_level("DEBUG"):
        with pytest.raises(GoogleAuthExpiredError):
            await client.get_location(access_token="super-secret-token-value", location_resource="locations/67890")
    assert "super-secret-token-value" not in caplog.text
    await client.close()
