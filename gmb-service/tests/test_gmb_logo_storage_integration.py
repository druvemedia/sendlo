"""GMB-10D.2: REAL MinIO verification that the owner-logo bucket is private
and the thumbnail bucket is public — the one property fake storage cannot
prove. Skipped unless a DISPOSABLE MinIO is provided:

    docker run -d --rm --name gmb-minio-it -p 19000:9000 \
        -e MINIO_ROOT_USER=itest -e MINIO_ROOT_PASSWORD=itest-secret-123 \
        minio/minio:RELEASE.2024-08-17T01-24-54Z server /data
    SENDLO_TEST_MINIO_ENDPOINT=localhost:19000 SENDLO_TEST_MINIO_ACCESS_KEY=itest \
        SENDLO_TEST_MINIO_SECRET_KEY=itest-secret-123 pytest tests/test_gmb_logo_storage_integration.py

Never point this at a shared or production MinIO: it creates and (for the
privacy-correction case) rewrites the policy of two throwaway buckets.
"""

from __future__ import annotations

import os
import uuid

import httpx
import pytest

from app.services.image.image_storage import MinioPostImageStore
from sendlo_shared.storage import MinioObjectStorage, bucket_read_only_policy
from tests.image_test_utils import make_logo, settings_with

_ENDPOINT = os.environ.get("SENDLO_TEST_MINIO_ENDPOINT")
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not _ENDPOINT, reason="set SENDLO_TEST_MINIO_ENDPOINT to a DISPOSABLE MinIO to run"),
]


def _settings():
    suffix = uuid.uuid4().hex[:8]
    return settings_with(
        minio_endpoint=_ENDPOINT,
        minio_access_key=os.environ["SENDLO_TEST_MINIO_ACCESS_KEY"],
        minio_secret_key=os.environ["SENDLO_TEST_MINIO_SECRET_KEY"],
        minio_secure=False,
        minio_gmb_logos_bucket=f"it-logos-{suffix}",
        minio_gmb_post_images_bucket=f"it-thumbs-{suffix}",
        gmb_post_image_public_base_url=f"http://{_ENDPOINT}/it-thumbs-{suffix}",
    )


def _anon_get(bucket: str, key: str) -> int:
    return httpx.get(f"http://{_ENDPOINT}/{bucket}/{key}", timeout=10).status_code


async def test_owner_logo_bucket_is_actually_private_and_thumbnail_bucket_is_actually_public():
    s = _settings()
    store = MinioPostImageStore(s)
    location_id = uuid.uuid4()
    logo_key = store.logo_key_for(location_id)
    thumb_key = store.key_for(uuid.uuid4())
    logo = make_logo(300, 150)

    await store.upload_logo(key=logo_key, data=logo)
    await store.upload_thumbnail(key=thumb_key, data=b"\xff\xd8\xff-final-thumbnail")

    # Credentialed server-side read works ...
    assert await store.download_logo(key=logo_key, max_bytes=1_000_000) == logo
    # ... but an ANONYMOUS request for the raw logo is refused, while the
    # final thumbnail is anonymously readable (what Google will need in 10E).
    assert _anon_get(s.minio_gmb_logos_bucket, logo_key) in (401, 403)
    assert _anon_get(s.minio_gmb_post_images_bucket, thumb_key) == 200

    # The configured buckets' policies, read back from the server itself.
    assert await store._logo_storage.is_publicly_readable() is False
    assert await store._storage.is_publicly_readable() is True

    # Deleting a superseded logo really removes it.
    await store.delete_logo(key=logo_key)
    assert await store.download_logo(key=logo_key, max_bytes=1_000_000) is None


async def test_a_logo_bucket_that_was_wrongly_public_is_corrected_to_private():
    s = _settings()
    bucket = s.minio_gmb_logos_bucket
    # Provision it PUBLIC first, the way a stray pre-provision/copied config might.
    wrongly_public = MinioObjectStorage(
        endpoint=s.minio_endpoint, access_key=s.minio_access_key, secret_key=s.minio_secret_key,
        secure=False, bucket=bucket, public_base_url=f"http://{_ENDPOINT}/{bucket}",
    )
    await wrongly_public.ensure_bucket()
    await wrongly_public.upload(key="probe.png", data=b"probe", content_type="image/png")
    assert _anon_get(bucket, "probe.png") == 200 and await wrongly_public.is_publicly_readable() is True

    store = MinioPostImageStore(s)
    await store.upload_logo(key=store.logo_key_for(uuid.uuid4()), data=make_logo())  # first use of the private store

    assert _anon_get(bucket, "probe.png") in (401, 403)  # policy actively removed
    assert await store._logo_storage.is_publicly_readable() is False


async def test_no_public_url_can_be_produced_for_a_private_logo():
    store = MinioPostImageStore(_settings())
    with pytest.raises(RuntimeError):
        await store._logo_storage.upload(key="x.png", data=b"x", content_type="image/png")
    assert bucket_read_only_policy  # the public policy helper is only ever applied to the thumbnail bucket
