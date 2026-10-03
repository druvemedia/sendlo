"""GMB-12H-1: `GoogleBusinessProfileClient.patch_local_post` /
`delete_local_post` against a mocked HTTP transport (`respx`), never real
Google — same posture as `test_google_client_local_posts.py`."""

import json

import httpx
import pytest
import respx

from app.core.config import Settings
from app.services.google_client import (
    GoogleAuthExpiredError,
    GoogleBusinessProfileClient,
    GoogleInvalidRequestError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
)
from sendlo_shared.exceptions import ExternalServiceException

pytestmark = pytest.mark.asyncio

_BASE = "https://mybusiness.googleapis.com/v4"
_LOCATION = "accounts/12345/locations/67890"
_POST = f"{_LOCATION}/localPosts/abc-1"
_POST_URL = f"{_BASE}/{_POST}"
_CREATE_URL = f"{_BASE}/{_LOCATION}/localPosts"


def _client() -> GoogleBusinessProfileClient:
    return GoogleBusinessProfileClient(Settings(GMB_REVIEWS_BASE_URL=_BASE))


@respx.mock
async def test_patch_sends_exact_body_and_update_mask_to_the_existing_resource():
    route = respx.patch(_POST_URL).mock(
        return_value=httpx.Response(200, json={"name": _POST, "summary": "New text", "state": "LIVE"})
    )
    create = respx.post(_CREATE_URL).mock(return_value=httpx.Response(200, json={}))
    client = _client()

    result = await client.patch_local_post(
        access_token="tok",
        post_resource=_POST,
        fields={"summary": "New text", "callToAction": {"actionType": "BOOK", "url": "https://x.example/b"}},
        update_mask=["summary", "callToAction"],
    )

    assert result == {"name": _POST, "summary": "New text", "state": "LIVE"}
    req = route.calls.last.request
    assert req.method == "PATCH"
    assert req.url.path == f"/v4/{_POST}"
    assert req.url.params["updateMask"] == "summary,callToAction"
    assert req.headers["Authorization"] == "Bearer tok"
    assert json.loads(req.content) == {
        "summary": "New text",
        "callToAction": {"actionType": "BOOK", "url": "https://x.example/b"},
    }
    assert not create.called  # never a create
    await client.close()


@respx.mock
async def test_patch_mask_contains_only_the_requested_fields():
    route = respx.patch(_POST_URL).mock(return_value=httpx.Response(200, json={"name": _POST}))
    client = _client()
    await client.patch_local_post(access_token="t", post_resource=_POST, fields={"summary": "x"}, update_mask=["summary"])
    req = route.calls.last.request
    assert req.url.params["updateMask"] == "summary"
    assert "media" not in json.loads(req.content)
    await client.close()


async def test_patch_refuses_an_empty_mask():
    client = _client()
    with pytest.raises(ValueError):
        await client.patch_local_post(access_token="t", post_resource=_POST, fields={}, update_mask=[])
    await client.close()


@pytest.mark.parametrize(
    ("status", "exc"),
    [
        (401, GoogleAuthExpiredError),
        (403, GooglePermissionDeniedError),
        (404, GoogleResourceNotFoundError),
        (429, GoogleRateLimitedError),
        (400, GoogleInvalidRequestError),
        (500, ExternalServiceException),
    ],
)
@respx.mock
async def test_patch_errors_are_classified(status, exc):
    respx.patch(_POST_URL).mock(return_value=httpx.Response(status, json={"error": {"code": status, "message": "m"}}))
    client = _client()
    with pytest.raises(exc):
        await client.patch_local_post(access_token="t", post_resource=_POST, fields={"summary": "x"}, update_mask=["summary"])
    await client.close()


@respx.mock
async def test_delete_targets_the_exact_resource_and_returns_none():
    route = respx.delete(_POST_URL).mock(return_value=httpx.Response(200, json={}))
    create = respx.post(_CREATE_URL).mock(return_value=httpx.Response(200, json={}))
    client = _client()

    assert await client.delete_local_post(access_token="tok", post_resource=_POST) is None

    req = route.calls.last.request
    assert req.method == "DELETE" and req.url.path == f"/v4/{_POST}" and not req.content
    assert route.call_count == 1 and not create.called
    await client.close()


@respx.mock
async def test_delete_404_raises_not_found_for_the_service_to_interpret():
    respx.delete(_POST_URL).mock(return_value=httpx.Response(404, json={"error": {"code": 404, "message": "gone"}}))
    client = _client()
    with pytest.raises(GoogleResourceNotFoundError):
        await client.delete_local_post(access_token="t", post_resource=_POST)
    await client.close()


@pytest.mark.parametrize(
    ("status", "exc"),
    [(401, GoogleAuthExpiredError), (403, GooglePermissionDeniedError), (429, GoogleRateLimitedError), (500, ExternalServiceException)],
)
@respx.mock
async def test_delete_non_404_failures_propagate(status, exc):
    respx.delete(_POST_URL).mock(return_value=httpx.Response(status, json={"error": {"code": status, "message": "m"}}))
    client = _client()
    with pytest.raises(exc) as info:
        await client.delete_local_post(access_token="t", post_resource=_POST)
    assert not isinstance(info.value, GoogleResourceNotFoundError)
    await client.close()


@respx.mock
async def test_delete_transport_error_is_an_external_service_error():
    respx.delete(_POST_URL).mock(side_effect=httpx.ConnectTimeout("timed out"))
    client = _client()
    with pytest.raises(ExternalServiceException):
        await client.delete_local_post(access_token="t", post_resource=_POST)
    await client.close()


@respx.mock
async def test_patch_and_delete_never_log_the_access_token(caplog):
    secret = "super-secret-lifecycle-token"  # noqa: S105 - test fixture value
    respx.patch(_POST_URL).mock(return_value=httpx.Response(500, json={"error": {"code": 500, "message": "e"}}))
    respx.delete(_POST_URL).mock(return_value=httpx.Response(403, json={"error": {"code": 403, "message": "d"}}))
    client = _client()
    with pytest.raises(ExternalServiceException):
        await client.patch_local_post(access_token=secret, post_resource=_POST, fields={"summary": "x"}, update_mask=["summary"])
    with pytest.raises(ExternalServiceException):
        await client.delete_local_post(access_token=secret, post_resource=_POST)
    assert secret not in caplog.text
    await client.close()
