"""GMB-1: `GoogleBusinessProfileClient.list_business_accounts`/
`list_locations` against a mocked HTTP transport (`respx`), not real
Google servers. Verifies the request shape Google's current documented
`accounts.list` (My Business Account Management API v1) and
`accounts.locations.list` (Business Information API v1) contracts expect,
pagination on both, and status-code error classification.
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

_ACCOUNT_MGMT_BASE = "https://mybusinessaccountmanagement.googleapis.com/v1"
_BUSINESS_INFO_BASE = "https://mybusinessbusinessinformation.googleapis.com/v1"
_ACCOUNTS_URL = f"{_ACCOUNT_MGMT_BASE}/accounts"
_LOCATIONS_URL = f"{_BUSINESS_INFO_BASE}/accounts/12345/locations"


def _make_client(**overrides) -> GoogleBusinessProfileClient:
    settings = Settings(
        GMB_ACCOUNT_MANAGEMENT_BASE_URL=_ACCOUNT_MGMT_BASE,
        GMB_BUSINESS_INFORMATION_BASE_URL=_BUSINESS_INFO_BASE,
        **overrides,
    )
    return GoogleBusinessProfileClient(settings)


# ----------------------------------------------------------------------
# list_business_accounts — zero / one / multiple / pagination
# ----------------------------------------------------------------------
@respx.mock
async def test_list_business_accounts_zero():
    respx.get(_ACCOUNTS_URL).mock(return_value=httpx.Response(200, json={"accounts": []}))
    client = _make_client()
    assert await client.list_business_accounts(access_token="tok") == []
    await client.close()


@respx.mock
async def test_list_business_accounts_one():
    respx.get(_ACCOUNTS_URL).mock(
        return_value=httpx.Response(200, json={"accounts": [{"name": "accounts/1", "accountName": "A"}]})
    )
    client = _make_client()
    result = await client.list_business_accounts(access_token="tok")
    assert [a["name"] for a in result] == ["accounts/1"]
    await client.close()


@respx.mock
async def test_list_business_accounts_multiple_single_page():
    respx.get(_ACCOUNTS_URL).mock(
        return_value=httpx.Response(
            200,
            json={"accounts": [{"name": "accounts/1"}, {"name": "accounts/2"}, {"name": "accounts/3"}]},
        )
    )
    client = _make_client()
    result = await client.list_business_accounts(access_token="tok")
    assert [a["name"] for a in result] == ["accounts/1", "accounts/2", "accounts/3"]
    await client.close()


@respx.mock
async def test_list_business_accounts_follows_pagination():
    """The core GMB-1 fix: `accounts.list`'s documented pageSize
    default/max is 20 — a Google identity with more than one page of
    accessible accounts must not be silently truncated."""
    route = respx.get(_ACCOUNTS_URL)
    route.side_effect = [
        httpx.Response(200, json={"accounts": [{"name": "accounts/1"}], "nextPageToken": "page-2"}),
        httpx.Response(200, json={"accounts": [{"name": "accounts/2"}]}),
    ]
    client = _make_client()
    result = await client.list_business_accounts(access_token="tok")

    assert [a["name"] for a in result] == ["accounts/1", "accounts/2"]
    assert route.call_count == 2
    second_request = route.calls[1].request
    assert "pageToken=page-2" in str(second_request.url)
    await client.close()


@respx.mock
async def test_list_business_accounts_respects_max_pages_bound():
    """A non-terminating `nextPageToken` sequence must not loop forever —
    bounded by `account_discovery_max_pages`, mirroring the existing
    `location_discovery_max_pages` safety cap."""
    route = respx.get(_ACCOUNTS_URL).mock(
        return_value=httpx.Response(200, json={"accounts": [{"name": "accounts/x"}], "nextPageToken": "always-more"})
    )
    client = _make_client(GMB_ACCOUNT_DISCOVERY_MAX_PAGES=3)

    result = await client.list_business_accounts(access_token="tok")

    assert route.call_count == 3
    assert len(result) == 3
    await client.close()


@respx.mock
async def test_list_business_accounts_sends_bearer_token():
    route = respx.get(_ACCOUNTS_URL).mock(return_value=httpx.Response(200, json={"accounts": []}))
    client = _make_client()
    await client.list_business_accounts(access_token="my-token")
    assert route.calls.last.request.headers["Authorization"] == "Bearer my-token"
    await client.close()


# ----------------------------------------------------------------------
# list_locations — zero / one / multiple / pagination / malformed
# ----------------------------------------------------------------------
@respx.mock
async def test_list_locations_zero():
    respx.get(_LOCATIONS_URL).mock(return_value=httpx.Response(200, json={}))
    client = _make_client()
    result = await client.list_locations(access_token="tok", account_resource="accounts/12345")
    assert result == []
    await client.close()


@respx.mock
async def test_list_locations_one():
    respx.get(_LOCATIONS_URL).mock(
        return_value=httpx.Response(200, json={"locations": [{"name": "locations/1", "title": "A"}]})
    )
    client = _make_client()
    result = await client.list_locations(access_token="tok", account_resource="accounts/12345")
    assert [l["name"] for l in result] == ["locations/1"]
    await client.close()


@respx.mock
async def test_list_locations_multiple():
    respx.get(_LOCATIONS_URL).mock(
        return_value=httpx.Response(
            200, json={"locations": [{"name": "locations/1"}, {"name": "locations/2"}]}
        )
    )
    client = _make_client()
    result = await client.list_locations(access_token="tok", account_resource="accounts/12345")
    assert len(result) == 2
    await client.close()


@respx.mock
async def test_list_locations_follows_pagination():
    route = respx.get(_LOCATIONS_URL)
    route.side_effect = [
        httpx.Response(200, json={"locations": [{"name": "locations/1"}], "nextPageToken": "page-2"}),
        httpx.Response(200, json={"locations": [{"name": "locations/2"}]}),
    ]
    client = _make_client()
    result = await client.list_locations(access_token="tok", account_resource="accounts/12345")
    assert [l["name"] for l in result] == ["locations/1", "locations/2"]
    assert route.call_count == 2
    await client.close()


@respx.mock
async def test_list_locations_sends_required_read_mask():
    route = respx.get(_LOCATIONS_URL).mock(return_value=httpx.Response(200, json={"locations": []}))
    client = _make_client()
    await client.list_locations(access_token="tok", account_resource="accounts/12345")
    assert "readMask=name" in str(route.calls.last.request.url).replace("%2C", ",")
    await client.close()


@respx.mock
async def test_list_locations_malformed_response_missing_key_returns_empty():
    respx.get(_LOCATIONS_URL).mock(return_value=httpx.Response(200, json={"unexpectedField": 1}))
    client = _make_client()
    result = await client.list_locations(access_token="tok", account_resource="accounts/12345")
    assert result == []
    await client.close()


# ----------------------------------------------------------------------
# Error classification — shared by both discovery calls
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("url_fixture", "call"),
    [
        ("accounts", "list_business_accounts"),
        ("locations", "list_locations"),
    ],
)
class TestDiscoveryErrorClassification:
    async def _call(self, client, call, url_fixture):
        if call == "list_business_accounts":
            return await client.list_business_accounts(access_token="tok")
        return await client.list_locations(access_token="tok", account_resource="accounts/12345")

    def _url(self, url_fixture):
        return _ACCOUNTS_URL if url_fixture == "accounts" else _LOCATIONS_URL

    @respx.mock
    async def test_401_raises_auth_expired(self, url_fixture, call):
        respx.get(self._url(url_fixture)).mock(return_value=httpx.Response(401, json={"error": {"code": 401, "message": "invalid token"}}))
        client = _make_client()
        with pytest.raises(GoogleAuthExpiredError):
            await self._call(client, call, url_fixture)
        await client.close()

    @respx.mock
    async def test_403_raises_permission_denied(self, url_fixture, call):
        respx.get(self._url(url_fixture)).mock(return_value=httpx.Response(403, json={"error": {"code": 403, "message": "forbidden"}}))
        client = _make_client()
        with pytest.raises(GooglePermissionDeniedError):
            await self._call(client, call, url_fixture)
        await client.close()

    @respx.mock
    async def test_404_raises_resource_not_found(self, url_fixture, call):
        respx.get(self._url(url_fixture)).mock(return_value=httpx.Response(404, json={"error": {"code": 404, "message": "not found"}}))
        client = _make_client()
        with pytest.raises(GoogleResourceNotFoundError):
            await self._call(client, call, url_fixture)
        await client.close()

    @respx.mock
    async def test_429_raises_rate_limited_with_retry_after(self, url_fixture, call):
        respx.get(self._url(url_fixture)).mock(
            return_value=httpx.Response(
                429, json={"error": {"code": 429, "message": "quota"}}, headers={"Retry-After": "12"}
            )
        )
        client = _make_client()
        with pytest.raises(GoogleRateLimitedError) as exc:
            await self._call(client, call, url_fixture)
        assert exc.value.retry_after_seconds == 12.0
        await client.close()

    @respx.mock
    async def test_500_raises_generic_external_service_exception(self, url_fixture, call):
        respx.get(self._url(url_fixture)).mock(return_value=httpx.Response(500, json={"error": {"code": 500, "message": "boom"}}))
        client = _make_client()
        with pytest.raises(ExternalServiceException):
            await self._call(client, call, url_fixture)
        await client.close()

    @respx.mock
    async def test_connection_error_raises_external_service_exception(self, url_fixture, call):
        respx.get(self._url(url_fixture)).mock(side_effect=httpx.ConnectError("refused"))
        client = _make_client()
        with pytest.raises(ExternalServiceException):
            await self._call(client, call, url_fixture)
        await client.close()
