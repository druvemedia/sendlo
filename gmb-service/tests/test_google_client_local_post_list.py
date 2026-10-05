"""GMB-12I-1: `GoogleBusinessProfileClient.list_local_posts` against a mocked
HTTP transport (`respx`), never real Google."""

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

_BASE = "https://mybusiness.googleapis.com/v4"
_LOCATION = "accounts/12345/locations/67890"
_LIST_URL = f"{_BASE}/{_LOCATION}/localPosts"


def _client() -> GoogleBusinessProfileClient:
    return GoogleBusinessProfileClient(Settings(GMB_REVIEWS_BASE_URL=_BASE))


@respx.mock
async def test_list_requests_one_page_and_returns_only_verification_fields():
    route = respx.get(_LIST_URL).mock(return_value=httpx.Response(200, json={
        "localPosts": [{
            "name": f"{_LOCATION}/localPosts/1", "summary": "Hello", "createTime": "2026-10-04T16:49:53.123456789Z",
            "state": "LIVE", "topicType": "STANDARD", "callToAction": {"actionType": "CALL"},
            "media": [{"mediaFormat": "PHOTO", "googleUrl": "https://lh3.example/x"}],
            "searchUrl": "https://local.google.com/x", "languageCode": "en", "updateTime": "2026-10-04T16:50:00Z",
        }],
        "nextPageToken": "tok-2",
    }))
    client = _client()
    posts, next_token = await client.list_local_posts(access_token="tok", location_resource=_LOCATION, page_size=100)

    req = route.calls.last.request
    assert req.method == "GET" and req.url.path == f"/v4/{_LOCATION}/localPosts"
    assert dict(req.url.params) == {"pageSize": "100"}
    assert req.headers["Authorization"] == "Bearer tok"
    assert next_token == "tok-2"
    assert set(posts[0]) == {"name", "summary", "createTime", "state", "topicType", "callToAction", "media"}
    await client.close()


@respx.mock
async def test_list_sends_the_page_token_for_later_pages():
    route = respx.get(_LIST_URL).mock(return_value=httpx.Response(200, json={"localPosts": []}))
    client = _client()
    await client.list_local_posts(access_token="t", location_resource=_LOCATION, page_size=50, page_token="tok-2")
    assert dict(route.calls.last.request.url.params) == {"pageSize": "50", "pageToken": "tok-2"}
    await client.close()


@respx.mock
async def test_empty_location_returns_no_posts_and_no_token():
    """Verified live: an empty location answers `{}` (no keys at all)."""
    respx.get(_LIST_URL).mock(return_value=httpx.Response(200, json={}))
    client = _client()
    assert await client.list_local_posts(access_token="t", location_resource=_LOCATION, page_size=100) == ([], None)
    await client.close()


@pytest.mark.parametrize(
    ("status", "exc"),
    [(401, GoogleAuthExpiredError), (403, GooglePermissionDeniedError), (404, GoogleResourceNotFoundError),
     (429, GoogleRateLimitedError), (500, ExternalServiceException)],
)
@respx.mock
async def test_list_errors_are_classified(status, exc):
    respx.get(_LIST_URL).mock(return_value=httpx.Response(status, json={"error": {"code": status, "message": "m"}}))
    client = _client()
    with pytest.raises(exc):
        await client.list_local_posts(access_token="t", location_resource=_LOCATION, page_size=100)
    await client.close()


@respx.mock
async def test_list_is_read_only():
    get = respx.get(_LIST_URL).mock(return_value=httpx.Response(200, json={}))
    post = respx.post(_LIST_URL).mock(return_value=httpx.Response(200, json={}))
    client = _client()
    await client.list_local_posts(access_token="t", location_resource=_LOCATION, page_size=100)
    assert get.call_count == 1 and not post.called
    await client.close()
