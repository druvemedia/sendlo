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


# ----------------------------------------------------------------------
# Phase 0C, item #21: raised exception messages must carry only Google's
# documented error.code/error.message fields (truncated), never the full
# raw response body — the shared exception handler logs `AppException.
# message` verbatim, so anything embedded here reaches the logs unfiltered.
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_list_reviews_page_403_message_is_sanitized_not_the_raw_body():
    huge_raw_body = {
        "error": {
            "code": 403,
            "message": "The caller does not have permission",
            # Stands in for "whatever else a real error response might
            # contain" — must not leak through.
            "extra_noise": "x" * 5000,
        }
    }
    respx.get(_REVIEWS_URL).mock(return_value=httpx.Response(403, json=huge_raw_body))
    client = _make_client()

    with pytest.raises(GooglePermissionDeniedError) as exc_info:
        await client.list_reviews_page(access_token="fake-token", location_resource=_LOCATION_RESOURCE)
    await client.close()

    message = str(exc_info.value)
    assert "The caller does not have permission" in message
    assert "403" in message
    assert "x" * 5000 not in message
    assert len(message) < 500


@pytest.mark.asyncio
@respx.mock
async def test_list_reviews_page_5xx_message_is_sanitized_not_the_raw_body():
    huge_raw_body = {
        "error": {
            "code": 500,
            "message": "Internal error",
            "extra_noise": "x" * 5000,
        }
    }
    respx.get(_REVIEWS_URL).mock(return_value=httpx.Response(500, json=huge_raw_body))
    client = _make_client()

    with pytest.raises(ExternalServiceException) as exc_info:
        await client.list_reviews_page(access_token="fake-token", location_resource=_LOCATION_RESOURCE)
    await client.close()

    message = str(exc_info.value)
    assert "Internal error" in message
    assert "500" in message
    assert "x" * 5000 not in message
    assert len(message) < 500


@pytest.mark.asyncio
@respx.mock
async def test_generic_request_error_message_is_sanitized_not_the_raw_body():
    """Covers `_request()`'s own `HTTPStatusError` branch — used by every
    OAuth/account/location method, not just `list_reviews_page` (which
    deliberately bypasses `_request` for its own status-aware classification,
    per that method's docstring)."""
    huge_raw_body = {
        "error": {
            "code": 400,
            "message": "Invalid grant",
            "extra_noise": "x" * 5000,
        }
    }
    respx.post("https://oauth2.googleapis.com/revoke").mock(return_value=httpx.Response(400, json=huge_raw_body))
    settings = Settings(GMB_OAUTH_REVOKE_URL="https://oauth2.googleapis.com/revoke")
    client = GoogleBusinessProfileClient(settings)

    with pytest.raises(ExternalServiceException) as exc_info:
        await client.revoke_token(token="fake-token")
    await client.close()

    message = str(exc_info.value)
    assert "Invalid grant" in message
    assert "400" in message
    assert "x" * 5000 not in message
    assert len(message) < 500


@pytest.mark.asyncio
@respx.mock
async def test_list_reviews_page_200_with_malformed_json_raises_external_service_exception():
    """GMB-3: `list_reviews_page` bypasses `_request` for its own status-
    aware classification and had reimplemented the 200-branch without
    `_request`'s existing malformed-JSON guard — an unparsable 200 body
    must raise a controlled `ExternalServiceException` (retryable by
    `ReviewSyncService._fetch_page_with_retry`), not a raw, unclassified
    `json.JSONDecodeError`."""
    respx.get(_REVIEWS_URL).mock(
        return_value=httpx.Response(200, content=b"not json", headers={"content-type": "application/json"})
    )
    client = _make_client()

    with pytest.raises(ExternalServiceException) as exc_info:
        await client.list_reviews_page(access_token="fake-token", location_resource=_LOCATION_RESOURCE)
    assert not isinstance(
        exc_info.value,
        (GoogleAuthExpiredError, GooglePermissionDeniedError, GoogleResourceNotFoundError, GoogleRateLimitedError),
    )
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_list_reviews_page_never_logs_the_access_token(caplog):
    """GMB-3 security audit item: the token is only ever sent in the
    `Authorization` header, never the URL/query string, and no log call in
    `list_reviews_page`/`_log_error` includes request headers — so a
    distinctive token value must never appear in any log record across a
    full range of outcomes (success, every classified error, and the
    malformed-response path)."""
    secret_token = "super-secret-access-token-xyz"  # noqa: S105 - test fixture value, not a real credential
    outcomes = [
        httpx.Response(200, json={"reviews": []}),
        httpx.Response(401, json={"error": {"code": 401, "message": "Invalid Credentials"}}),
        httpx.Response(403, json={"error": {"code": 403, "message": "denied"}}),
        httpx.Response(404, json={"error": {"code": 404, "message": "not found"}}),
        httpx.Response(429, json={"error": {"code": 429, "message": "quota"}}),
        httpx.Response(500, json={"error": {"code": 500, "message": "internal"}}),
        httpx.Response(200, content=b"not json"),
    ]

    for outcome in outcomes:
        with respx.mock:
            respx.get(_REVIEWS_URL).mock(return_value=outcome)
            client = _make_client()
            try:
                await client.list_reviews_page(access_token=secret_token, location_resource=_LOCATION_RESOURCE)
            except ExternalServiceException:
                pass
            await client.close()

    for record in caplog.records:
        assert secret_token not in record.getMessage()
        assert secret_token not in str(record.__dict__)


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
