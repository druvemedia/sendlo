"""GMB-PHOTOS-1: REAL MinIO verification that the business-photo bucket is PRIVATE —
the one property fake storage cannot prove. Skipped unless a DISPOSABLE MinIO is provided
(same posture as `test_gmb_logo_storage_integration.py`):

    SENDLO_TEST_MINIO_ENDPOINT=localhost:19000 SENDLO_TEST_MINIO_ACCESS_KEY=itest \\
        SENDLO_TEST_MINIO_SECRET_KEY=itest-secret-123 pytest tests/test_gmb_location_photo_storage_integration.py

Never point this at a shared or production MinIO: it creates throwaway buckets and, for
the privacy-correction case, rewrites one's policy.
"""

from __future__ import annotations

import os
import uuid

import httpx
import pytest

from app.services.image.photo_storage import LocationPhotoStore
from sendlo_shared.storage import MinioObjectStorage, bucket_read_only_policy
from tests.image_test_utils import make_image, settings_with

_ENDPOINT = os.environ.get("SENDLO_TEST_MINIO_ENDPOINT")
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not _ENDPOINT, reason="set SENDLO_TEST_MINIO_ENDPOINT to a DISPOSABLE MinIO to run"),
]


def _settings(bucket: str):
    return settings_with(
        minio_endpoint=_ENDPOINT,
        minio_access_key=os.environ["SENDLO_TEST_MINIO_ACCESS_KEY"],
        minio_secret_key=os.environ["SENDLO_TEST_MINIO_SECRET_KEY"],
        minio_secure=False,
        minio_gmb_location_photos_bucket=bucket,
    )


def _anon_get(bucket: str, key: str) -> int:
    return httpx.get(f"http://{_ENDPOINT}/{bucket}/{key}", timeout=10).status_code


async def test_photos_round_trip_and_are_never_anonymously_readable():
    bucket = f"it-photos-{uuid.uuid4().hex[:8]}"
    store = LocationPhotoStore(_settings(bucket))
    key = store.key_for(uuid.uuid4(), uuid.uuid4())
    data = make_image(600, 400)
    await store.store(key=key, data=data)
    assert await store.download(key=key, max_bytes=len(data)) == data
    assert await store.download(key=key, max_bytes=len(data) - 1) is None  # bounded read
    assert _anon_get(bucket, key) == 403
    await store.delete(key=key)
    assert await store.download(key=key, max_bytes=len(data)) is None


async def test_a_bucket_that_was_made_public_is_corrected_to_private():
    bucket = f"it-photos-{uuid.uuid4().hex[:8]}"
    s = _settings(bucket)
    public = MinioObjectStorage(endpoint=s.minio_endpoint, access_key=s.minio_access_key, secret_key=s.minio_secret_key,
                                secure=False, bucket=bucket, public_base_url=f"http://{_ENDPOINT}/{bucket}")
    await public.ensure_bucket()
    public._client.set_bucket_policy(bucket, bucket_read_only_policy(bucket))
    store = LocationPhotoStore(s)
    key = store.key_for(uuid.uuid4(), uuid.uuid4())
    await store.store(key=key, data=make_image(600, 400))  # first private write removes the policy
    assert _anon_get(bucket, key) == 403


async def test_keys_of_any_other_shape_are_refused():
    store = LocationPhotoStore(_settings(f"it-photos-{uuid.uuid4().hex[:8]}"))
    for key in ("../x.jpg", "thumbnails/abc.jpg", f"{uuid.uuid4()}/{uuid.uuid4()}.png"):
        with pytest.raises(ValueError):
            await store.store(key=key, data=b"x")
        assert await store.download(key=key, max_bytes=10) is None


async def test_a_real_delete_is_confirmed_and_repeating_it_is_still_confirmed():
    bucket = f"it-photos-{uuid.uuid4().hex[:8]}"
    store = LocationPhotoStore(_settings(bucket))
    key = store.key_for(uuid.uuid4(), uuid.uuid4())
    await store.store(key=key, data=make_image(600, 400))
    raw = store._storage
    assert await raw.exists(key=key) is True
    assert await store.delete(key=key) is True
    assert await raw.exists(key=key) is False  # MinIO's authoritative "no such key"
    assert await store.delete(key=key) is True  # idempotent
    assert await MinioObjectStorage(
        endpoint=_ENDPOINT, access_key=os.environ["SENDLO_TEST_MINIO_ACCESS_KEY"],
        secret_key=os.environ["SENDLO_TEST_MINIO_SECRET_KEY"], secure=False,
        bucket=f"it-missing-{uuid.uuid4().hex[:8]}", public_read=False,
    ).exists(key=key) is False  # a bucket that does not exist: the object is absent too
