"""Audit PH-01: Sendlo's own photo store failing is not the same as the photo being gone.

Before the fix every failed read became a permanent, non-retryable `LOCAL_COPY_MISSING`: a MinIO restart lost every
queued photo. Now only a confirmed "no such object" is permanent; an outage, a timeout or any other storage error goes
through the normal retry/backoff and the photo publishes once the store is back.

Worker tests use the rollback `db_session` and the in-memory bucket (`FakeMinio.read_error` simulates the outage). The
last group talks to a real, DISPOSABLE MinIO when `SENDLO_TEST_MINIO_ENDPOINT` is set (see
`test_gmb_location_photo_storage_integration.py`).
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta

import pytest

from app.repositories.gmb_location_photo_repository import GmbLocationPhotoRepository
from app.services.image.photo_storage import LocationPhotoStore
from app.core.config import get_settings
from sendlo_shared.storage import MinioObjectStorage, StorageOperationError
from sendlo_shared.utils import utcnow
from tests.image_test_utils import FakeMinio, make_image, settings_with
from tests.test_gmb_location_photo_worker import SETTINGS, _claim_and_run, _queued, _row, bucket, google  # noqa: F401

pytestmark = pytest.mark.asyncio
MAX = SETTINGS.gmb_location_photo_max_attempts


async def _make_due(db, photo_id) -> None:
    row = await _row(db, photo_id)
    row.next_attempt_at = utcnow() - timedelta(seconds=1)
    await db.commit()


async def test_an_outage_requeues_with_backoff_and_the_photo_publishes_after_recovery(db_session, google, bucket):
    _, photo, data = await _queued(db_session, google, bucket)
    bucket.read_error = StorageOperationError("reading an object failed in bucket photos")
    before = utcnow()

    assert await _claim_and_run(db_session, google, bucket, photo) == "requeued"
    row = await _row(db_session, photo.id)
    assert (row.status, row.failure_reason, row.failure_retryable) == ("QUEUED", "STORAGE_UNAVAILABLE", True)
    assert row.next_attempt_at >= before + timedelta(seconds=SETTINGS.gmb_location_photo_retry_base_seconds - 1)
    assert row.object_key is not None and google.media_call_log == []  # nothing sent, nothing forgotten
    assert await GmbLocationPhotoRepository(db_session).claim(photo.id) is None  # waits for its backoff

    bucket.read_error = None  # the store is back
    await _make_due(db_session, photo.id)
    assert await _claim_and_run(db_session, google, bucket, photo) == "published"
    row = await _row(db_session, photo.id)
    assert row.status == "PUBLISHED" and row.failure_reason is None
    assert google.uploaded_media_bytes == [data]


async def test_repeated_outages_use_the_normal_retries_then_fail_retryable(db_session, google, bucket):
    _, photo, _ = await _queued(db_session, google, bucket)
    bucket.read_error = ConnectionError("connection refused")
    outcomes = []
    for _ in range(MAX):
        outcomes.append(await _claim_and_run(db_session, google, bucket, photo))
        if outcomes[-1] == "requeued":
            await _make_due(db_session, photo.id)
    assert outcomes == ["requeued"] * (MAX - 1) + ["failed"]
    row = await _row(db_session, photo.id)
    assert (row.status, row.failure_reason, row.failure_retryable) == ("FAILED", "STORAGE_UNAVAILABLE", True)
    assert row.attempt_count == MAX and row.object_key is not None  # the owner's retry can still send it
    assert google.media_call_log == []


async def test_a_store_that_does_not_answer_is_retried_not_missing(db_session, google, bucket):
    class _Hanging(FakeMinio):
        async def download_strict(self, *, key, max_bytes):
            await asyncio.sleep(3600)

    hanging = _Hanging()
    _, photo, _ = await _queued(db_session, google, hanging)
    store = LocationPhotoStore(get_settings(), storage=hanging, download_timeout_seconds=0.05)
    from app.workers import location_photo_worker

    token = await GmbLocationPhotoRepository(db_session).claim(photo.id)
    await db_session.commit()
    publisher = location_photo_worker.build_publisher(db_session, SETTINGS, google=google, store=store)
    assert await asyncio.wait_for(publisher.run(photo.id, token), 10) == "requeued"
    assert (await _row(db_session, photo.id)).failure_reason == "STORAGE_UNAVAILABLE"


async def test_a_confirmed_missing_object_is_still_a_permanent_failure(db_session, google, bucket):
    _, photo, _ = await _queued(db_session, google, bucket)
    bucket.objects.clear()
    assert await _claim_and_run(db_session, google, bucket, photo) == "failed"
    row = await _row(db_session, photo.id)
    assert (row.status, row.failure_reason, row.failure_retryable) == ("FAILED", "LOCAL_COPY_MISSING", False)


async def test_a_copy_too_large_to_send_is_unusable_not_missing(db_session, google, bucket):
    _, photo, _ = await _queued(db_session, google, bucket)
    bucket.objects[photo.object_key] = b"x" * (SETTINGS.gmb_location_photo_max_bytes + 1)
    assert await _claim_and_run(db_session, google, bucket, photo) == "failed"
    row = await _row(db_session, photo.id)
    assert (row.failure_reason, row.failure_retryable) == ("LOCAL_COPY_UNUSABLE", False)
    assert google.media_call_log == []


# ----------------------------------------------------------------------------------- a real, disposable MinIO
_ENDPOINT = os.environ.get("SENDLO_TEST_MINIO_ENDPOINT")
real_minio = pytest.mark.skipif(not _ENDPOINT, reason="set SENDLO_TEST_MINIO_ENDPOINT to a DISPOSABLE MinIO to run")


def _real_store(bucket: str, *, endpoint: str | None = None, timeout: float = 30.0) -> LocationPhotoStore:
    s = settings_with(
        minio_endpoint=endpoint or _ENDPOINT, minio_access_key=os.environ.get("SENDLO_TEST_MINIO_ACCESS_KEY", "x"),
        minio_secret_key=os.environ.get("SENDLO_TEST_MINIO_SECRET_KEY", "x"), minio_secure=False,
        minio_gmb_location_photos_bucket=bucket,
    )
    return LocationPhotoStore(s, download_timeout_seconds=timeout)


@real_minio
async def test_real_store_tells_missing_from_unreadable():
    bucket = f"it-ph01-{uuid.uuid4().hex[:8]}"
    store = _real_store(bucket)
    key = store.key_for(uuid.uuid4(), uuid.uuid4())
    data = make_image(600, 400)
    await store.store(key=key, data=data)
    assert await store.download_strict(key=key, max_bytes=len(data)) == data
    assert await store.download_strict(key=store.key_for(uuid.uuid4(), uuid.uuid4()), max_bytes=10) is None

    s = settings_with(minio_endpoint=_ENDPOINT)
    no_bucket = MinioObjectStorage(
        endpoint=_ENDPOINT, access_key=os.environ["SENDLO_TEST_MINIO_ACCESS_KEY"],
        secret_key=os.environ["SENDLO_TEST_MINIO_SECRET_KEY"], secure=False,
        bucket=f"it-absent-{uuid.uuid4().hex[:8]}", public_base_url=f"http://{s.minio_endpoint}/x",
    )
    with pytest.raises(StorageOperationError):  # a missing BUCKET is not a missing photo
        await no_bucket.download_strict(key=key, max_bytes=len(data))


@real_minio
async def test_an_unreachable_store_is_a_storage_error_not_missing():
    store = _real_store("it-unreachable", endpoint="t9-no-such-host.invalid:9000", timeout=20)
    with pytest.raises(StorageOperationError):
        await store.download_strict(key=store.key_for(uuid.uuid4(), uuid.uuid4()), max_bytes=10)


@pytest.mark.skipif(not os.environ.get("SENDLO_TEST_MINIO_OUTAGE_KEY"),
                    reason="run while the disposable MinIO is paused; SENDLO_TEST_MINIO_OUTAGE_KEY names a stored key")
async def test_a_paused_store_is_a_storage_error():
    bucket, key = os.environ["SENDLO_TEST_MINIO_OUTAGE_KEY"].split(":", 1)
    with pytest.raises(StorageOperationError):
        await _real_store(bucket, timeout=3).download_strict(key=key, max_bytes=10_000_000)


@pytest.mark.skipif(not os.environ.get("SENDLO_TEST_MINIO_OUTAGE_SETUP"), reason="prepares the paused-store check")
async def test_prepare_outage_key():
    bucket = os.environ["SENDLO_TEST_MINIO_OUTAGE_SETUP"]
    store = _real_store(bucket)
    key = store.key_for(uuid.uuid4(), uuid.uuid4())
    await store.store(key=key, data=make_image(600, 400))
    print(f"OUTAGE_KEY={bucket}:{key}")
