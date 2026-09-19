"""Tests for `GoogleBusinessProfileClient.get_review`/`update_review_reply`
(GMB-5) against a mocked HTTP transport (`respx`), not real Google
servers — same posture as `test_google_client_reviews.py`. Verifies the
client builds the request Google's current documented
`accounts.locations.reviews.get`/`.updateReply` (legacy My Business API
v4) contract expects, and classifies each documented error status
correctly via the generic `_request(..., classify_errors=True)` path.
"""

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

_REVIEWS_BASE_URL = "https://mybusiness.googleapis.com/v4"
_REVIEW_RESOURCE = "accounts/12345/locations/67890/reviews/rev-1"
_REVIEW_URL = f"{_REVIEWS_BASE_URL}/{_REVIEW_RESOURCE}"
_REPLY_URL = f"{_REVIEWS_BASE_URL}/{_REVIEW_RESOURCE}/reply"


def _make_client() -> GoogleBusinessProfileClient:
    return GoogleBusinessProfileClient(Settings(GMB_REVIEWS_BASE_URL=_REVIEWS_BASE_URL))


# ----------------------------------------------------------------------
# get_review
# ----------------------------------------------------------------------
@respx.mock
async def test_get_review_builds_expected_request_and_returns_body():
    route = respx.get(_REVIEW_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "name": _REVIEW_RESOURCE,
                "comment": "Great service!",
                "reviewReply": {"comment": "Thanks!", "updateTime": "2026-08-01T00:00:00Z"},
                "reviewReplyUrl": "https://business.google.com/reply/x",
            },
        )
    )
    client = _make_client()

    result = await client.get_review(access_token="fake-token", review_resource=_REVIEW_RESOURCE)

    assert result["reviewReply"]["comment"] == "Thanks!"
    assert result["reviewReplyUrl"] == "https://business.google.com/reply/x"
    assert route.calls.last.request.headers["Authorization"] == "Bearer fake-token"
    await client.close()


@respx.mock
async def test_get_review_with_no_reply_returns_empty_reviewreply():
    respx.get(_REVIEW_URL).mock(return_value=httpx.Response(200, json={"name": _REVIEW_RESOURCE, "comment": "Hi"}))
    client = _make_client()

    result = await client.get_review(access_token="fake-token", review_resource=_REVIEW_RESOURCE)

    assert "reviewReply" not in result
    await client.close()


@respx.mock
async def test_get_review_401_raises_auth_expired():
    respx.get(_REVIEW_URL).mock(return_value=httpx.Response(401, json={"error": {"code": 401, "message": "Invalid Credentials"}}))
    client = _make_client()

    with pytest.raises(GoogleAuthExpiredError):
        await client.get_review(access_token="stale-token", review_resource=_REVIEW_RESOURCE)
    await client.close()


@respx.mock
async def test_get_review_403_raises_permission_denied():
    respx.get(_REVIEW_URL).mock(return_value=httpx.Response(403, json={"error": {"code": 403, "message": "denied"}}))
    client = _make_client()

    with pytest.raises(GooglePermissionDeniedError):
        await client.get_review(access_token="fake-token", review_resource=_REVIEW_RESOURCE)
    await client.close()


@respx.mock
async def test_get_review_404_raises_not_found():
    respx.get(_REVIEW_URL).mock(return_value=httpx.Response(404, json={"error": {"code": 404, "message": "not found"}}))
    client = _make_client()

    with pytest.raises(GoogleResourceNotFoundError):
        await client.get_review(access_token="fake-token", review_resource=_REVIEW_RESOURCE)
    await client.close()


@respx.mock
async def test_get_review_429_raises_rate_limited_with_retry_after():
    respx.get(_REVIEW_URL).mock(
        return_value=httpx.Response(429, headers={"Retry-After": "15"}, json={"error": {"code": 429, "message": "quota"}})
    )
    client = _make_client()

    with pytest.raises(GoogleRateLimitedError) as exc_info:
        await client.get_review(access_token="fake-token", review_resource=_REVIEW_RESOURCE)
    assert exc_info.value.retry_after_seconds == 15.0
    await client.close()


@respx.mock
async def test_get_review_5xx_raises_generic_external_service_exception():
    respx.get(_REVIEW_URL).mock(return_value=httpx.Response(500, json={"error": {"code": 500, "message": "internal"}}))
    client = _make_client()

    with pytest.raises(ExternalServiceException) as exc_info:
        await client.get_review(access_token="fake-token", review_resource=_REVIEW_RESOURCE)
    assert not isinstance(
        exc_info.value, (GoogleAuthExpiredError, GooglePermissionDeniedError, GoogleResourceNotFoundError, GoogleRateLimitedError)
    )
    await client.close()


@respx.mock
async def test_get_review_malformed_response_raises_external_service_exception():
    respx.get(_REVIEW_URL).mock(return_value=httpx.Response(200, content=b"not json"))
    client = _make_client()

    with pytest.raises(ExternalServiceException):
        await client.get_review(access_token="fake-token", review_resource=_REVIEW_RESOURCE)
    await client.close()


# ----------------------------------------------------------------------
# update_review_reply
# ----------------------------------------------------------------------
@respx.mock
async def test_update_review_reply_sends_only_comment():
    route = respx.put(_REPLY_URL).mock(
        return_value=httpx.Response(200, json={"comment": "Thank you!", "updateTime": "2026-08-01T00:00:00Z"})
    )
    client = _make_client()

    result = await client.update_review_reply(
        access_token="fake-token", review_resource=_REVIEW_RESOURCE, comment="Thank you!"
    )

    assert result["comment"] == "Thank you!"
    request = route.calls.last.request
    assert request.headers["Authorization"] == "Bearer fake-token"
    import json as _json

    body = _json.loads(request.content)
    assert body == {"comment": "Thank you!"}
    await client.close()


@respx.mock
async def test_update_review_reply_401_raises_auth_expired():
    respx.put(_REPLY_URL).mock(return_value=httpx.Response(401, json={"error": {"code": 401, "message": "Invalid Credentials"}}))
    client = _make_client()

    with pytest.raises(GoogleAuthExpiredError):
        await client.update_review_reply(access_token="stale-token", review_resource=_REVIEW_RESOURCE, comment="x")
    await client.close()


@respx.mock
async def test_update_review_reply_403_raises_permission_denied():
    respx.put(_REPLY_URL).mock(return_value=httpx.Response(403, json={"error": {"code": 403, "message": "unverified location"}}))
    client = _make_client()

    with pytest.raises(GooglePermissionDeniedError):
        await client.update_review_reply(access_token="fake-token", review_resource=_REVIEW_RESOURCE, comment="x")
    await client.close()


@respx.mock
async def test_update_review_reply_404_raises_not_found():
    respx.put(_REPLY_URL).mock(return_value=httpx.Response(404, json={"error": {"code": 404, "message": "not found"}}))
    client = _make_client()

    with pytest.raises(GoogleResourceNotFoundError):
        await client.update_review_reply(access_token="fake-token", review_resource=_REVIEW_RESOURCE, comment="x")
    await client.close()


@respx.mock
async def test_update_review_reply_429_raises_rate_limited():
    respx.put(_REPLY_URL).mock(return_value=httpx.Response(429, json={"error": {"code": 429, "message": "quota"}}))
    client = _make_client()

    with pytest.raises(GoogleRateLimitedError):
        await client.update_review_reply(access_token="fake-token", review_resource=_REVIEW_RESOURCE, comment="x")
    await client.close()


@respx.mock
async def test_update_review_reply_5xx_raises_generic_external_service_exception():
    respx.put(_REPLY_URL).mock(return_value=httpx.Response(503, json={"error": {"code": 503, "message": "unavailable"}}))
    client = _make_client()

    with pytest.raises(ExternalServiceException) as exc_info:
        await client.update_review_reply(access_token="fake-token", review_resource=_REVIEW_RESOURCE, comment="x")
    assert not isinstance(
        exc_info.value, (GoogleAuthExpiredError, GooglePermissionDeniedError, GoogleResourceNotFoundError, GoogleRateLimitedError)
    )
    await client.close()


@respx.mock
async def test_update_review_reply_transport_error_raises_external_service_exception():
    respx.put(_REPLY_URL).mock(side_effect=httpx.ConnectTimeout("connect timed out"))
    client = _make_client()

    with pytest.raises(ExternalServiceException):
        await client.update_review_reply(access_token="fake-token", review_resource=_REVIEW_RESOURCE, comment="x")
    await client.close()


@respx.mock
async def test_update_review_reply_never_logs_the_access_token(caplog):
    secret_token = "super-secret-publish-token"  # noqa: S105 - test fixture value
    outcomes = [
        httpx.Response(200, json={"comment": "hi"}),
        httpx.Response(401, json={"error": {"code": 401, "message": "bad token"}}),
        httpx.Response(403, json={"error": {"code": 403, "message": "denied"}}),
        httpx.Response(500, json={"error": {"code": 500, "message": "err"}}),
    ]
    for outcome in outcomes:
        with respx.mock:
            respx.put(_REPLY_URL).mock(return_value=outcome)
            client = _make_client()
            try:
                await client.update_review_reply(
                    access_token=secret_token, review_resource=_REVIEW_RESOURCE, comment="hi"
                )
            except ExternalServiceException:
                pass
            await client.close()

    for record in caplog.records:
        assert secret_token not in record.getMessage()
        assert secret_token not in str(record.__dict__)
