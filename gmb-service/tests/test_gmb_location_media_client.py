"""GMB-PHOTOS-1: the Google media client methods on the wire (`httpx.MockTransport` —
no network): exact URLs, bodies and headers of Google's byte-upload flow
(`media:startUpload` -> `/upload/v1/media/{ref}?upload_type=media` -> `media.create`
with `dataRef`), delete, the trimmed list, and how each error status is classified."""

from __future__ import annotations

import json

import httpx
import pytest

from app.core.config import get_settings
from app.services.google_client import (
    GoogleAuthExpiredError,
    GoogleBusinessProfileClient,
    GoogleInvalidRequestError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
)
from sendlo_shared.exceptions import ExternalServiceException

pytestmark = pytest.mark.asyncio

LOC = "accounts/111/locations/222"


def _client(handler) -> tuple[GoogleBusinessProfileClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def _record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(_record))
    return GoogleBusinessProfileClient(get_settings(), http_client=http), seen


async def test_start_upload_posts_an_empty_body_and_returns_the_resource_name():
    client, seen = _client(lambda r: httpx.Response(200, json={"resourceName": "ref/abc-123"}))
    ref = await client.start_media_upload(access_token="tok", location_resource=LOC)
    assert ref == "ref/abc-123"
    req = seen[0]
    assert req.method == "POST"
    assert str(req.url) == f"{get_settings().gmb_reviews_base_url}/{LOC}/media:startUpload"
    assert req.headers["Authorization"] == "Bearer tok" and req.content == b""


@pytest.mark.parametrize("body", [{}, {"resourceName": ""}, {"resourceName": "a?b"}, {"resourceName": 5}])
async def test_start_upload_without_a_usable_resource_name_fails(body):
    client, _ = _client(lambda r: httpx.Response(200, json=body))
    with pytest.raises(ExternalServiceException):
        await client.start_media_upload(access_token="tok", location_resource=LOC)


async def test_bytes_are_uploaded_raw_to_the_upload_endpoint():
    client, seen = _client(lambda r: httpx.Response(200, json={}))
    await client.upload_media_bytes(access_token="tok", upload_resource="ref/abc-123", data=b"\xff\xd8jpeg",
                                    content_type="image/jpeg")
    req = seen[0]
    assert req.method == "POST"
    assert req.url.path == "/upload/v1/media/ref/abc-123"
    assert req.url.params["upload_type"] == "media"
    assert req.headers["Content-Type"] == "image/jpeg" and req.content == b"\xff\xd8jpeg"
    assert req.extensions["timeout"]["read"] == get_settings().gmb_media_upload_timeout_seconds


async def test_create_sends_a_photo_with_the_data_ref_and_category():
    created = {"name": f"{LOC}/media/m1", "mediaFormat": "PHOTO"}
    client, seen = _client(lambda r: httpx.Response(200, json=created))
    item = await client.create_location_media(access_token="tok", location_resource=LOC,
                                              upload_resource="ref/abc-123", category="INTERIOR")
    assert item == created
    req = seen[0]
    assert str(req.url) == f"{get_settings().gmb_reviews_base_url}/{LOC}/media"
    assert json.loads(req.content) == {
        "mediaFormat": "PHOTO", "locationAssociation": {"category": "INTERIOR"}, "dataRef": {"resourceName": "ref/abc-123"},
    }
    assert "sourceUrl" not in req.content.decode()  # never a public URL


@pytest.mark.parametrize(
    "status, exc",
    [
        (400, GoogleInvalidRequestError),
        (422, GoogleInvalidRequestError),
        (401, GoogleAuthExpiredError),
        (404, GoogleResourceNotFoundError),
        (429, GoogleRateLimitedError),
    ],
)
async def test_create_errors_are_classified(status, exc):
    client, _ = _client(lambda r: httpx.Response(status, json={"error": {"code": status, "message": "nope"}}))
    with pytest.raises(exc):
        await client.create_location_media(access_token="tok", location_resource=LOC, upload_resource="r", category="ADDITIONAL")


async def test_a_5xx_on_create_is_unclassified_so_the_worker_treats_it_as_ambiguous():
    client, _ = _client(lambda r: httpx.Response(503, json={"error": {"code": 503}}))
    with pytest.raises(ExternalServiceException) as info:
        await client.create_location_media(access_token="tok", location_resource=LOC, upload_resource="r", category="ADDITIONAL")
    assert type(info.value) is ExternalServiceException


async def test_delete_targets_the_exact_media_name_and_classifies_404():
    client, seen = _client(lambda r: httpx.Response(200, content=b""))
    await client.delete_location_media(access_token="tok", media_name=f"{LOC}/media/m1")
    assert seen[0].method == "DELETE" and str(seen[0].url) == f"{get_settings().gmb_reviews_base_url}/{LOC}/media/m1"

    gone, _ = _client(lambda r: httpx.Response(404, json={"error": {"code": 404}}))
    with pytest.raises(GoogleResourceNotFoundError):
        await gone.delete_location_media(access_token="tok", media_name=f"{LOC}/media/m1")


async def test_list_returns_only_identifying_fields_and_the_next_token():
    body = {"mediaItems": [{"name": f"{LOC}/media/m1", "mediaFormat": "PHOTO", "googleUrl": "https://lh3/x",
                            "thumbnailUrl": "https://lh3/t", "createTime": "2026-10-01T00:00:00Z",
                            "insights": {"viewCount": "9"}}], "nextPageToken": "p2"}
    client, seen = _client(lambda r: httpx.Response(200, json=body))
    items, token = await client.list_location_media_page(access_token="tok", location_resource=LOC, page_token="p1")
    assert token == "p2"
    assert items == [{"name": f"{LOC}/media/m1", "mediaFormat": "PHOTO", "createTime": "2026-10-01T00:00:00Z"}]
    assert seen[0].url.params["pageToken"] == "p1"


async def test_get_media_reads_the_exact_item_and_classifies_404():
    body = {"name": f"{LOC}/media/m1", "mediaFormat": "PHOTO", "googleUrl": "https://lh3/x", "createTime": "2026-10-01T00:00:00Z"}
    client, seen = _client(lambda r: httpx.Response(200, json=body))
    item = await client.get_location_media(access_token="tok", media_name=f"{LOC}/media/m1")
    assert item == {"name": f"{LOC}/media/m1", "mediaFormat": "PHOTO", "createTime": "2026-10-01T00:00:00Z"}
    assert seen[0].method == "GET" and str(seen[0].url) == f"{get_settings().gmb_reviews_base_url}/{LOC}/media/m1"
    assert seen[0].headers["Authorization"] == "Bearer tok"

    gone, _ = _client(lambda r: httpx.Response(404, json={"error": {"code": 404}}))
    with pytest.raises(GoogleResourceNotFoundError):
        await gone.get_location_media(access_token="tok", media_name=f"{LOC}/media/m1")


@pytest.mark.parametrize(
    "response, exc",
    [
        (httpx.Response(401, json={"error": {"code": 401}}), GoogleAuthExpiredError),
        (httpx.Response(429, json={"error": {"code": 429}}), GoogleRateLimitedError),
        (httpx.Response(503, json={"error": {"code": 503}}), ExternalServiceException),
        (httpx.Response(200, content=b"not json"), ExternalServiceException),
    ],
)
async def test_get_media_failures_are_never_a_404(response, exc):
    client, _ = _client(lambda r: response)
    with pytest.raises(exc) as info:
        await client.get_location_media(access_token="tok", media_name=f"{LOC}/media/m1")
    assert not isinstance(info.value, GoogleResourceNotFoundError)


async def test_get_media_with_an_unexpected_body_shape_returns_nothing_identifying():
    client, _ = _client(lambda r: httpx.Response(200, json=["not", "an", "object"]))
    assert await client.get_location_media(access_token="tok", media_name=f"{LOC}/media/m1") == {}
