"""GMB-10B-1: `GoogleBusinessProfileClient.get_categories` (`categories:
batchGet`) against a mocked HTTP transport (`respx`) — verifies the
request shape matches Google's current documented `categories.batchGet`
(Business Information API v1) contract (`view=FULL`, repeated `names`),
the empty-input short-circuit (no Google call), and status-code error
classification (reusing the same classified exceptions every other client
method already uses).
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
)
from sendlo_shared.exceptions import ExternalServiceException

pytestmark = pytest.mark.asyncio

_BUSINESS_INFO_BASE = "https://mybusinessbusinessinformation.googleapis.com/v1"
_CATEGORIES_URL = f"{_BUSINESS_INFO_BASE}/categories:batchGet"


def _make_client(**overrides) -> GoogleBusinessProfileClient:
    settings = Settings(GMB_BUSINESS_INFORMATION_BASE_URL=_BUSINESS_INFO_BASE, **overrides)
    return GoogleBusinessProfileClient(settings)


@respx.mock
async def test_get_categories_sends_repeated_names_and_view_full():
    route = respx.get(_CATEGORIES_URL).mock(return_value=httpx.Response(200, json={"categories": []}))
    client = _make_client()

    await client.get_categories(
        access_token="tok", category_names=["categories/gcid:hair_salon", "categories/gcid:nail_salon"]
    )

    sent_url = str(route.calls.last.request.url)
    assert sent_url.count("names=") == 2
    assert "categories%2Fgcid%3Ahair_salon" in sent_url
    assert "categories%2Fgcid%3Anail_salon" in sent_url
    assert "view=FULL" in sent_url
    await client.close()


@respx.mock
async def test_get_categories_empty_input_makes_no_google_call():
    route = respx.get(_CATEGORIES_URL).mock(return_value=httpx.Response(200, json={"categories": []}))
    client = _make_client()

    result = await client.get_categories(access_token="tok", category_names=[])

    assert result == []
    assert route.call_count == 0
    await client.close()


@respx.mock
async def test_get_categories_returns_service_types():
    respx.get(_CATEGORIES_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "categories": [
                    {
                        "name": "categories/gcid:hair_salon",
                        "displayName": "Hair Salon",
                        "serviceTypes": [{"serviceTypeId": "haircut", "displayName": "Haircut"}],
                    }
                ]
            },
        )
    )
    client = _make_client()

    result = await client.get_categories(access_token="tok", category_names=["categories/gcid:hair_salon"])

    assert result[0]["serviceTypes"][0]["displayName"] == "Haircut"
    await client.close()


@respx.mock
async def test_get_categories_missing_categories_key_returns_empty_list():
    respx.get(_CATEGORIES_URL).mock(return_value=httpx.Response(200, json={}))
    client = _make_client()

    result = await client.get_categories(access_token="tok", category_names=["categories/gcid:hair_salon"])

    assert result == []
    await client.close()


@respx.mock
async def test_get_categories_401_raises_auth_expired():
    respx.get(_CATEGORIES_URL).mock(return_value=httpx.Response(401, json={"error": {"code": 401, "message": "bad"}}))
    client = _make_client()
    with pytest.raises(GoogleAuthExpiredError):
        await client.get_categories(access_token="tok", category_names=["categories/gcid:hair_salon"])
    await client.close()


@respx.mock
async def test_get_categories_403_raises_permission_denied():
    respx.get(_CATEGORIES_URL).mock(return_value=httpx.Response(403, json={"error": {"code": 403, "message": "no"}}))
    client = _make_client()
    with pytest.raises(GooglePermissionDeniedError):
        await client.get_categories(access_token="tok", category_names=["categories/gcid:hair_salon"])
    await client.close()


@respx.mock
async def test_get_categories_429_raises_rate_limited():
    respx.get(_CATEGORIES_URL).mock(
        return_value=httpx.Response(429, json={"error": {"code": 429, "message": "quota"}}, headers={"Retry-After": "3"})
    )
    client = _make_client()
    with pytest.raises(GoogleRateLimitedError):
        await client.get_categories(access_token="tok", category_names=["categories/gcid:hair_salon"])
    await client.close()


@respx.mock
async def test_get_categories_5xx_raises_external_service_exception():
    respx.get(_CATEGORIES_URL).mock(return_value=httpx.Response(500, json={"error": {"code": 500, "message": "boom"}}))
    client = _make_client()
    with pytest.raises(ExternalServiceException):
        await client.get_categories(access_token="tok", category_names=["categories/gcid:hair_salon"])
    await client.close()
