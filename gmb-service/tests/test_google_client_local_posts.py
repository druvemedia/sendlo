"""Tests for `GoogleBusinessProfileClient.create_local_post`/
`get_local_post` (GMB-6) against a mocked HTTP transport (`respx`), not
real Google servers — same posture as `test_google_client_reviews.py`/
`test_google_client_reply_publishing.py`.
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
_LOCATION_RESOURCE = "accounts/12345/locations/67890"
_POSTS_URL = f"{_REVIEWS_BASE_URL}/{_LOCATION_RESOURCE}/localPosts"
_POST_RESOURCE = f"{_LOCATION_RESOURCE}/localPosts/fake-1"
_POST_URL = f"{_REVIEWS_BASE_URL}/{_POST_RESOURCE}"


def _make_client() -> GoogleBusinessProfileClient:
    return GoogleBusinessProfileClient(Settings(GMB_REVIEWS_BASE_URL=_REVIEWS_BASE_URL))


# ----------------------------------------------------------------------
# create_local_post
# ----------------------------------------------------------------------
@respx.mock
async def test_create_local_post_builds_expected_request():
    route = respx.post(_POSTS_URL).mock(
        return_value=httpx.Response(
            200, json={"name": _POST_RESOURCE, "summary": "Big news!", "state": "LIVE"}
        )
    )
    client = _make_client()

    result = await client.create_local_post(
        access_token="fake-token",
        location_resource=_LOCATION_RESOURCE,
        post={"languageCode": "en", "summary": "Big news!", "topicType": "STANDARD"},
    )

    assert result["name"] == _POST_RESOURCE
    assert result["state"] == "LIVE"
    request = route.calls.last.request
    assert request.headers["Authorization"] == "Bearer fake-token"
    import json as _json

    body = _json.loads(request.content)
    assert body == {"languageCode": "en", "summary": "Big news!", "topicType": "STANDARD"}
    await client.close()


@respx.mock
async def test_create_local_post_401_raises_auth_expired():
    respx.post(_POSTS_URL).mock(return_value=httpx.Response(401, json={"error": {"code": 401, "message": "bad token"}}))
    client = _make_client()

    with pytest.raises(GoogleAuthExpiredError):
        await client.create_local_post(
            access_token="stale-token", location_resource=_LOCATION_RESOURCE, post={"summary": "x"}
        )
    await client.close()


@respx.mock
async def test_create_local_post_403_raises_permission_denied():
    respx.post(_POSTS_URL).mock(return_value=httpx.Response(403, json={"error": {"code": 403, "message": "unverified"}}))
    client = _make_client()

    with pytest.raises(GooglePermissionDeniedError):
        await client.create_local_post(
            access_token="fake-token", location_resource=_LOCATION_RESOURCE, post={"summary": "x"}
        )
    await client.close()


@respx.mock
async def test_create_local_post_404_raises_not_found():
    respx.post(_POSTS_URL).mock(return_value=httpx.Response(404, json={"error": {"code": 404, "message": "not found"}}))
    client = _make_client()

    with pytest.raises(GoogleResourceNotFoundError):
        await client.create_local_post(
            access_token="fake-token", location_resource=_LOCATION_RESOURCE, post={"summary": "x"}
        )
    await client.close()


@respx.mock
async def test_create_local_post_429_raises_rate_limited():
    respx.post(_POSTS_URL).mock(return_value=httpx.Response(429, json={"error": {"code": 429, "message": "quota"}}))
    client = _make_client()

    with pytest.raises(GoogleRateLimitedError):
        await client.create_local_post(
            access_token="fake-token", location_resource=_LOCATION_RESOURCE, post={"summary": "x"}
        )
    await client.close()


@respx.mock
async def test_create_local_post_5xx_raises_generic_external_service_exception():
    respx.post(_POSTS_URL).mock(return_value=httpx.Response(500, json={"error": {"code": 500, "message": "internal"}}))
    client = _make_client()

    with pytest.raises(ExternalServiceException) as exc_info:
        await client.create_local_post(
            access_token="fake-token", location_resource=_LOCATION_RESOURCE, post={"summary": "x"}
        )
    assert not isinstance(
        exc_info.value, (GoogleAuthExpiredError, GooglePermissionDeniedError, GoogleResourceNotFoundError, GoogleRateLimitedError)
    )
    await client.close()


@respx.mock
async def test_create_local_post_transport_error_raises_external_service_exception():
    respx.post(_POSTS_URL).mock(side_effect=httpx.ConnectTimeout("connect timed out"))
    client = _make_client()

    with pytest.raises(ExternalServiceException):
        await client.create_local_post(
            access_token="fake-token", location_resource=_LOCATION_RESOURCE, post={"summary": "x"}
        )
    await client.close()


@respx.mock
async def test_create_local_post_malformed_response_raises_external_service_exception():
    respx.post(_POSTS_URL).mock(return_value=httpx.Response(200, content=b"not json"))
    client = _make_client()

    with pytest.raises(ExternalServiceException):
        await client.create_local_post(
            access_token="fake-token", location_resource=_LOCATION_RESOURCE, post={"summary": "x"}
        )
    await client.close()


# ----------------------------------------------------------------------
# get_local_post
# ----------------------------------------------------------------------
@respx.mock
async def test_get_local_post_builds_expected_request():
    respx.get(_POST_URL).mock(return_value=httpx.Response(200, json={"name": _POST_RESOURCE, "summary": "Big news!", "state": "LIVE"}))
    client = _make_client()

    result = await client.get_local_post(access_token="fake-token", post_resource=_POST_RESOURCE)

    assert result["state"] == "LIVE"
    await client.close()


@respx.mock
async def test_get_local_post_404_raises_not_found():
    respx.get(_POST_URL).mock(return_value=httpx.Response(404, json={"error": {"code": 404, "message": "gone"}}))
    client = _make_client()

    with pytest.raises(GoogleResourceNotFoundError):
        await client.get_local_post(access_token="fake-token", post_resource=_POST_RESOURCE)
    await client.close()


@respx.mock
async def test_get_local_post_401_raises_auth_expired():
    respx.get(_POST_URL).mock(return_value=httpx.Response(401, json={"error": {"code": 401, "message": "bad token"}}))
    client = _make_client()

    with pytest.raises(GoogleAuthExpiredError):
        await client.get_local_post(access_token="stale-token", post_resource=_POST_RESOURCE)
    await client.close()


@respx.mock
async def test_create_local_post_never_logs_the_access_token(caplog):
    secret_token = "super-secret-post-token"  # noqa: S105 - test fixture value
    outcomes = [
        httpx.Response(200, json={"name": _POST_RESOURCE, "state": "LIVE"}),
        httpx.Response(401, json={"error": {"code": 401, "message": "bad token"}}),
        httpx.Response(403, json={"error": {"code": 403, "message": "denied"}}),
        httpx.Response(500, json={"error": {"code": 500, "message": "err"}}),
    ]
    for outcome in outcomes:
        with respx.mock:
            respx.post(_POSTS_URL).mock(return_value=outcome)
            client = _make_client()
            try:
                await client.create_local_post(
                    access_token=secret_token,
                    location_resource=_LOCATION_RESOURCE,
                    post={"summary": "hi"},
                )
            except ExternalServiceException:
                pass
            await client.close()

    for record in caplog.records:
        assert secret_token not in record.getMessage()
        assert secret_token not in str(record.__dict__)
