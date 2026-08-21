"""Tests for `GoogleBusinessProfileClient.list_reviews_page` against a
mocked HTTP transport (`respx`), not real Google servers — this project's
Business Profile API access is pending Google approval (0 QPM) as of
Phase 2, so there is no live endpoint to test against regardless. Verifies
the client builds the request Google's current documented
`accounts.locations.reviews.list` (legacy My Business API v4) contract
expects, and classifies each documented error status correctly.
"""

import httpx
import pytest
import respx

from app.core.config import Settings
from app.services.google_client import (
    GoogleAuthExpiredError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
    GoogleBusinessProfileClient,
    parse_star_rating,
)
from sendlo_shared.exceptions import ExternalServiceException

# Deliberately no module-level `pytestmark = pytest.mark.asyncio` (unlike
# this project's other test modules) — this file mixes async HTTP tests
# with sync `test_parse_star_rating` parametrized cases; each async test
# below carries its own `@pytest.mark.asyncio` instead, same as
# instagram-service's `test_graph_client.py`.

_REVIEWS_BASE_URL = "https://mybusiness.googleapis.com/v4"
_LOCATION_RESOURCE = "accounts/12345/locations/67890"
_REVIEWS_URL = f"{_REVIEWS_BASE_URL}/{_LOCATION_RESOURCE}/reviews"


def _make_client() -> GoogleBusinessProfileClient:
    settings = Settings(GMB_REVIEWS_BASE_URL=_REVIEWS_BASE_URL)
    return GoogleBusinessProfileClient(settings)


@pytest.mark.asyncio
@respx.mock
async def test_list_reviews_page_builds_expected_request():
    route = respx.get(_REVIEWS_URL).mock(
        return_value=httpx.Response(200, json={"reviews": [], "nextPageToken": "next-token-abc"})
    )
    client = _make_client()

    result = await client.list_reviews_page(
        access_token="fake-token", location_resource=_LOCATION_RESOURCE, page_size=50
    )

    assert result["nextPageToken"] == "next-token-abc"
    request = route.calls.last.request
    assert request.headers["Authorization"] == "Bearer fake-token"
    assert "pageSize=50" in str(request.url)
    assert "orderBy=updateTime" in str(request.url)
    assert "pageToken" not in str(request.url)
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_list_reviews_page_passes_page_token():
    route = respx.get(_REVIEWS_URL).mock(return_value=httpx.Response(200, json={"reviews": []}))
    client = _make_client()

    await client.list_reviews_page(
        access_token="fake-token", location_resource=_LOCATION_RESOURCE, page_token="page-2-token"
    )

    assert "pageToken=page-2-token" in str(route.calls.last.request.url)
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_list_reviews_page_returns_reviews_array():
    respx.get(_REVIEWS_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "reviews": [
                    {
                        "name": f"{_LOCATION_RESOURCE}/reviews/rev-1",
                        "reviewId": "rev-1",
                        "reviewer": {"displayName": "Jane D.", "isAnonymous": False},
                        "starRating": "FIVE",
                        "comment": "Great service!",
                        "createTime": "2026-08-01T00:00:00Z",
                        "updateTime": "2026-08-01T00:00:00Z",
                    }
                ],
                "averageRating": 5.0,
                "totalReviewCount": 1,
            },
        )
    )
    client = _make_client()

    result = await client.list_reviews_page(access_token="fake-token", location_resource=_LOCATION_RESOURCE)

    assert result["reviews"][0]["reviewId"] == "rev-1"
    assert "nextPageToken" not in result
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_list_reviews_page_401_raises_auth_expired():
    respx.get(_REVIEWS_URL).mock(
        return_value=httpx.Response(401, json={"error": {"code": 401, "message": "Invalid Credentials"}})
    )
    client = _make_client()

    with pytest.raises(GoogleAuthExpiredError):
        await client.list_reviews_page(access_token="stale-token", location_resource=_LOCATION_RESOURCE)
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_list_reviews_page_403_raises_permission_denied():
    respx.get(_REVIEWS_URL).mock(
        return_value=httpx.Response(403, json={"error": {"code": 403, "message": "The caller does not have permission"}})
    )
    client = _make_client()

    with pytest.raises(GooglePermissionDeniedError):
        await client.list_reviews_page(access_token="fake-token", location_resource=_LOCATION_RESOURCE)
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_list_reviews_page_404_raises_not_found():
    respx.get(_REVIEWS_URL).mock(return_value=httpx.Response(404, json={"error": {"code": 404, "message": "Not found"}}))
    client = _make_client()

    with pytest.raises(GoogleResourceNotFoundError):
        await client.list_reviews_page(access_token="fake-token", location_resource=_LOCATION_RESOURCE)
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_list_reviews_page_429_with_retry_after_header():
    respx.get(_REVIEWS_URL).mock(
        return_value=httpx.Response(
            429, headers={"Retry-After": "30"}, json={"error": {"code": 429, "message": "Quota exceeded"}}
        )
    )
    client = _make_client()

    with pytest.raises(GoogleRateLimitedError) as exc_info:
        await client.list_reviews_page(access_token="fake-token", location_resource=_LOCATION_RESOURCE)
    assert exc_info.value.retry_after_seconds == 30.0
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_list_reviews_page_429_without_retry_after_header():
    respx.get(_REVIEWS_URL).mock(return_value=httpx.Response(429, json={"error": {"code": 429, "message": "Quota exceeded"}}))
    client = _make_client()

    with pytest.raises(GoogleRateLimitedError) as exc_info:
        await client.list_reviews_page(access_token="fake-token", location_resource=_LOCATION_RESOURCE)
    assert exc_info.value.retry_after_seconds is None
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_list_reviews_page_5xx_raises_generic_external_service_exception():
    respx.get(_REVIEWS_URL).mock(return_value=httpx.Response(500, json={"error": {"code": 500, "message": "Internal error"}}))
    client = _make_client()

    with pytest.raises(ExternalServiceException) as exc_info:
        await client.list_reviews_page(access_token="fake-token", location_resource=_LOCATION_RESOURCE)
    assert not isinstance(exc_info.value, (GoogleAuthExpiredError, GooglePermissionDeniedError, GoogleResourceNotFoundError, GoogleRateLimitedError))
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_list_reviews_page_transport_error_raises_external_service_exception():
    respx.get(_REVIEWS_URL).mock(side_effect=httpx.ConnectTimeout("connect timed out"))
    client = _make_client()

    with pytest.raises(ExternalServiceException):
        await client.list_reviews_page(access_token="fake-token", location_resource=_LOCATION_RESOURCE)
    await client.close()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("ONE", 1),
        ("TWO", 2),
        ("THREE", 3),
        ("FOUR", 4),
        ("FIVE", 5),
        ("STAR_RATING_UNSPECIFIED", None),
        (None, None),
        ("", None),
        ("NOT_A_REAL_VALUE", None),
    ],
)
def test_parse_star_rating(value, expected):
    assert parse_star_rating(value) == expected
