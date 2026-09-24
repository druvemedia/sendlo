"""GMB-10E: REAL end-to-end proof of what Google will do — thumbnail object in
MinIO -> the repo's own Nginx config -> plain HTTP GET -> 200 `image/jpeg` —
plus the negative space (private logo, bucket listing, traversal, writes).
Skipped unless a DISPOSABLE MinIO *and* an Nginx running the repo's
`infra/nginx` config in front of it are provided:

    docker network create e10-net
    docker run -d --rm --name e10-minio --network e10-net --network-alias minio -p 19000:9000 \
        -e MINIO_ROOT_USER=itest -e MINIO_ROOT_PASSWORD=itest-secret-123 \
        minio/minio:RELEASE.2024-08-17T01-24-54Z server /data
    docker run -d --rm --name e10-nginx --network e10-net -p 18080:80 \
        -v $PWD/infra/nginx/nginx.conf:/etc/nginx/nginx.conf:ro \
        -v $PWD/infra/nginx/conf.d:/etc/nginx/conf.d:ro nginx:1.27-alpine
    SENDLO_TEST_MINIO_ENDPOINT=localhost:19000 SENDLO_TEST_MINIO_ACCESS_KEY=itest \
        SENDLO_TEST_MINIO_SECRET_KEY=itest-secret-123 SENDLO_TEST_NGINX_URL=http://localhost:18080 \
        pytest tests/test_gmb_post_media_nginx_integration.py

The buckets are the DEFAULT names (`gmb-post-images`, `gmb-logos`) because the
Nginx route is bound to that name — so never point this at a shared or
production MinIO.
"""

from __future__ import annotations

import os
import uuid

import httpx
import pytest

from app.services.image.image_storage import MinioPostImageStore
from app.services.image.media_eligibility import resolve_thumbnail_media
from tests.image_test_utils import make_image, make_logo, settings_with
from tests.test_gmb_post_media_publication import _post_row

_ENDPOINT = os.environ.get("SENDLO_TEST_MINIO_ENDPOINT")
_NGINX = os.environ.get("SENDLO_TEST_NGINX_URL")
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not (_ENDPOINT and _NGINX),
        reason="set SENDLO_TEST_MINIO_ENDPOINT and SENDLO_TEST_NGINX_URL (DISPOSABLE stack) to run",
    ),
]


def _settings():
    return settings_with(
        minio_endpoint=_ENDPOINT,
        minio_access_key=os.environ["SENDLO_TEST_MINIO_ACCESS_KEY"],
        minio_secret_key=os.environ["SENDLO_TEST_MINIO_SECRET_KEY"],
        minio_secure=False,
        gmb_post_image_public_base_url=f"{_NGINX}/gmb-post-images",
    )


async def test_generated_thumbnail_is_fetchable_through_nginx_and_becomes_photo_media(monkeypatch):
    s = _settings()
    store = MinioPostImageStore(s)
    row = _post_row(store)
    data = make_image(1200, 800)
    row.image_size_bytes = len(data)
    await store.upload_thumbnail(key=row.image_object_key, data=data)

    # localhost is (correctly) refused as a Google-fetchable base URL, so the
    # pre-flight reachability guess is bypassed here — the REAL fetch below is
    # what proves the route.
    monkeypatch.setattr("app.services.image.media_eligibility.public_base_is_google_fetchable", lambda _u: True)
    decision = await resolve_thumbnail_media(row, store=store, settings=s)
    media = decision.media
    assert media and media[0]["mediaFormat"] == "PHOTO"
    url = media[0]["sourceUrl"]
    assert url == f"{_NGINX}/gmb-post-images/{row.image_object_key}"

    got = httpx.get(url, timeout=10)  # exactly what Google's fetcher does
    assert got.status_code == 200
    assert got.headers["content-type"] == "image/jpeg"
    assert got.content == data and len(got.content) >= 10240
    assert httpx.head(url, timeout=10).status_code == 200
    assert "public" in got.headers.get("cache-control", "") and "immutable" not in got.headers["cache-control"]


async def test_nothing_else_is_reachable_through_the_route():
    s = _settings()
    store = MinioPostImageStore(s)
    thumb = store.key_for(uuid.uuid4())
    await store.upload_thumbnail(key=thumb, data=make_image(1200, 800))
    logo_key = store.logo_key_for(uuid.uuid4())
    await store.upload_logo(key=logo_key, data=make_logo(300, 150))
    get = lambda path: httpx.get(f"{_NGINX}{path}", timeout=10).status_code  # noqa: E731

    assert get(f"/gmb-post-images/{thumb}") == 200
    # private logo bucket: no route at all, by either bucket name
    assert get(f"/gmb-logos/{logo_key}") == 404
    assert get(f"/gmb-post-images/{logo_key}") == 404
    # listing / bucket root / other prefixes / traversal / wrong shape
    for path in (
        "/gmb-post-images/", "/gmb-post-images", "/gmb-post-images/?list-type=2",
        "/gmb-post-images/thumbnails/", "/gmb-post-images/other/x.jpg",
        f"/gmb-post-images/thumbnails/../{logo_key}", "/gmb-post-images/thumbnails/%2e%2e/x.jpg",
        f"/gmb-post-images/{thumb.upper()}", f"/gmb-post-images/{thumb}.png",
        "/minio/", "/minio/health/live",
    ):
        assert get(path) == 404, path
    # read-only: no writes/deletes through the public route
    url = f"{_NGINX}/gmb-post-images/{thumb}"
    for method in ("PUT", "POST", "DELETE"):
        assert httpx.request(method, url, content=b"x", timeout=10).status_code in (403, 405), method
    assert httpx.get(url, timeout=10).status_code == 200  # object untouched
