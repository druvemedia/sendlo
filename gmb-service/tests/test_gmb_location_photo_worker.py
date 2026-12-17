"""GMB-PHOTOS-1: `LocationPhotoPublisher` + repository claims against real Postgres
(rollback `db_session`), Google faked: the three-step upload, every failure class
(transient / definitive / ambiguous), the one forced token refresh, claim exclusivity,
stale-claim takeover, the retention sweeps, and `run_once` end to end (committed data)."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.core.config import get_settings
from app.db.session import database
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.gmb_location_photo import GmbLocationPhoto
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_photo_repository import GmbLocationPhotoRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.services.google_client import (
    GoogleAuthExpiredError,
    GoogleInvalidRequestError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
)
from app.services.image.photo_storage import LocationPhotoStore
from app.workers import location_photo_worker
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.utils import utcnow
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.image_test_utils import FakeMinio, make_image, settings_with
from tests.test_gmb_post_publishing_service import _enabled_location

pytestmark = pytest.mark.asyncio
SETTINGS = settings_with(gmb_location_photos_enabled=True)


async def _queued(db, google, bucket, *, location=None, **over):
    """A QUEUED photo with a stored private copy. Pass `location` to add more photos to
    the same location (the fake Google client is one Google user, so one owner)."""
    if location is None:
        location = await _enabled_location(db, uuid.uuid4(), client=google)
    owner = (await db.get(GmbAccount, location.gmb_account_id)).user_id
    photo_id = uuid.uuid4()
    key = f"{location.id}/{photo_id}.jpg"
    data = make_image(800, 600)
    await bucket.store(key=key, data=data, content_type="image/jpeg")
    fields = dict(
        id=photo_id, gmb_location_id=location.id, uploaded_by_user_id=owner, category="INTERIOR", status="QUEUED",
        object_key=key, content_sha256=uuid.uuid4().hex * 2, width=800, height=600, size_bytes=len(data),
        attempt_count=0,
    )
    photo = GmbLocationPhoto(**{**fields, **over})
    db.add(photo)
    await db.commit()
    return location, photo, data


def _publisher(db, google, bucket, settings=SETTINGS):
    return location_photo_worker.build_publisher(
        db, settings, google=google, store=LocationPhotoStore(get_settings(), storage=bucket)
    )


async def _claim_and_run(db, google, bucket, photo, settings=SETTINGS) -> str:
    token = await GmbLocationPhotoRepository(db).claim(photo.id)
    await db.commit()
    assert token is not None
    return await _publisher(db, google, bucket, settings).run(photo.id, token)


async def _row(db, photo_id) -> GmbLocationPhoto:
    return await db.scalar(select(GmbLocationPhoto).where(GmbLocationPhoto.id == photo_id).execution_options(populate_existing=True))


@pytest.fixture
def google():
    return FakeGoogleBusinessProfileClient()


@pytest.fixture
def bucket():
    return FakeMinio()


# ======================================================================
# success
# ======================================================================
async def test_upload_is_start_bytes_create_and_keeps_the_name_for_the_content_window(db_session, google, bucket):
    location, photo, data = await _queued(db_session, google, bucket)
    assert await _claim_and_run(db_session, google, bucket, photo) == "published"
    row = await _row(db_session, photo.id)
    assert row.status == "PUBLISHED" and row.google_media_name.startswith(f"{location.google_location_resource}/media/")
    assert row.google_content_expires_at == row.published_at + timedelta(days=get_settings().gmb_post_content_retention_days)
    assert row.google_create_started_at is None and row.claim_token is None and row.failure_reason is None
    assert [m for m, _ in google.media_call_log] == ["start_media_upload", "upload_media_bytes", "create_location_media"]
    assert google.uploaded_media_bytes == [data]  # the private copy, byte for byte
    assert google.media_call_log[2] == ("create_location_media", "INTERIOR")


async def test_a_401_gets_one_forced_refresh_then_the_same_step_again(db_session, google, bucket):
    _, photo, _ = await _queued(db_session, google, bucket)
    google.start_media_upload_queue = [GoogleAuthExpiredError("401")]
    assert await _claim_and_run(db_session, google, bucket, photo) == "published"
    assert google.refresh_calls == 1
    assert google.media_access_tokens[-1] == "refreshed-1"


async def test_an_unexpected_media_name_still_publishes_but_keeps_no_reference(db_session, google, bucket):
    _, photo, _ = await _queued(db_session, google, bucket)
    google.create_location_media_queue = [{"name": "accounts/9/locations/9/media/elsewhere"}]
    assert await _claim_and_run(db_session, google, bucket, photo) == "published"
    row = await _row(db_session, photo.id)
    assert row.status == "PUBLISHED" and row.google_media_name is None and row.google_content_expires_at is None


# ======================================================================
# failures
# ======================================================================
@pytest.mark.parametrize("step", ["start_media_upload_queue", "upload_media_bytes_queue"])
async def test_a_transient_failure_before_create_is_requeued_with_backoff(db_session, google, bucket, step):
    _, photo, _ = await _queued(db_session, google, bucket)
    setattr(google, step, [ExternalServiceException("Google API request failed: timed out")])
    before = utcnow()
    assert await _claim_and_run(db_session, google, bucket, photo) == "requeued"
    row = await _row(db_session, photo.id)
    assert row.status == "QUEUED" and row.failure_reason == "GOOGLE_UNAVAILABLE"
    assert row.next_attempt_at >= before + timedelta(seconds=SETTINGS.gmb_location_photo_retry_base_seconds - 1)
    assert row.google_create_started_at is None
    assert "create_location_media" not in [m for m, _ in google.media_call_log]
    assert await GmbLocationPhotoRepository(db_session).claim(photo.id) is None  # not due yet


async def test_transient_failures_stop_after_max_attempts(db_session, google, bucket):
    _, photo, _ = await _queued(db_session, google, bucket, attempt_count=SETTINGS.gmb_location_photo_max_attempts - 1)
    google.start_media_upload_queue = [ExternalServiceException("unavailable")]
    assert await _claim_and_run(db_session, google, bucket, photo) == "failed"
    row = await _row(db_session, photo.id)
    assert row.status == "FAILED" and row.failure_reason == "GOOGLE_UNAVAILABLE" and row.failure_retryable is True


async def test_a_429_on_create_is_definitive_so_it_is_requeued_not_unknown(db_session, google, bucket):
    _, photo, _ = await _queued(db_session, google, bucket)
    google.create_location_media_queue = [GoogleRateLimitedError("429", retry_after_seconds=900)]
    before = utcnow()
    assert await _claim_and_run(db_session, google, bucket, photo) == "requeued"
    row = await _row(db_session, photo.id)
    assert row.status == "QUEUED" and row.failure_reason == "GOOGLE_RATE_LIMITED"
    assert row.next_attempt_at >= before + timedelta(seconds=899) and row.google_create_started_at is None


async def test_an_ambiguous_create_is_unknown_and_never_retried_automatically(db_session, google, bucket):
    _, photo, _ = await _queued(db_session, google, bucket)
    google.create_location_media_queue = [ExternalServiceException("Google API request failed: read timeout")]
    assert await _claim_and_run(db_session, google, bucket, photo) == "unknown"
    row = await _row(db_session, photo.id)
    assert row.status == "UNKNOWN" and row.failure_reason == "CREATE_OUTCOME_UNKNOWN"
    assert row.google_create_started_at is not None and row.google_media_name is None
    repo = GmbLocationPhotoRepository(db_session)
    assert photo.id not in await repo.list_claimable(now=utcnow() + timedelta(days=1), limit=100)
    assert await repo.claim(photo.id) is None


@pytest.mark.parametrize(
    "exc, reason, retryable",
    [
        (GoogleInvalidRequestError("400", status_code=400), "GOOGLE_REJECTED", False),
        (GooglePermissionDeniedError("403"), "GOOGLE_PERMISSION_DENIED", True),
    ],
)
async def test_definitive_create_rejections_fail_without_ambiguity(db_session, google, bucket, exc, reason, retryable):
    _, photo, _ = await _queued(db_session, google, bucket)
    google.create_location_media_queue = [exc]
    assert await _claim_and_run(db_session, google, bucket, photo) == "failed"
    row = await _row(db_session, photo.id)
    assert (row.status, row.failure_reason, row.failure_retryable) == ("FAILED", reason, retryable)
    assert row.google_create_started_at is None  # definitive: nothing was created


async def test_auth_that_stays_rejected_after_the_refresh_fails_the_photo(db_session, google, bucket):
    _, photo, _ = await _queued(db_session, google, bucket)
    google.start_media_upload_queue = [GoogleAuthExpiredError("401"), GoogleAuthExpiredError("401")]
    assert await _claim_and_run(db_session, google, bucket, photo) == "failed"
    assert (await _row(db_session, photo.id)).failure_reason == "GOOGLE_AUTH_FAILED"


async def test_a_disconnected_account_fails_without_calling_google(db_session, google, bucket):
    location, photo, _ = await _queued(db_session, google, bucket)
    account = await db_session.get(GmbAccount, location.gmb_account_id)
    account.connected = False
    await db_session.commit()
    assert await _claim_and_run(db_session, google, bucket, photo) == "failed"
    row = await _row(db_session, photo.id)
    assert row.failure_reason == "ACCOUNT_DISCONNECTED" and row.failure_retryable is True
    assert google.media_call_log == []


async def test_a_disabled_location_fails_without_calling_google(db_session, google, bucket):
    location, photo, _ = await _queued(db_session, google, bucket)
    location.enabled = False
    await db_session.commit()
    assert await _claim_and_run(db_session, google, bucket, photo) == "failed"
    assert (await _row(db_session, photo.id)).failure_reason == "LOCATION_UNAVAILABLE"
    assert google.media_call_log == []


async def test_a_missing_private_copy_is_a_permanent_failure(db_session, google, bucket):
    _, photo, _ = await _queued(db_session, google, bucket)
    bucket.objects.clear()
    assert await _claim_and_run(db_session, google, bucket, photo) == "failed"
    row = await _row(db_session, photo.id)
    assert row.failure_reason == "LOCAL_COPY_MISSING" and row.failure_retryable is False
    assert google.media_call_log == []


# ======================================================================
# claims
# ======================================================================
async def test_exactly_one_claim_wins_and_a_lost_claim_does_nothing(db_session, google, bucket):
    _, photo, _ = await _queued(db_session, google, bucket)
    repo = GmbLocationPhotoRepository(db_session)
    token = await repo.claim(photo.id)
    assert token is not None and await repo.claim(photo.id) is None
    assert await _publisher(db_session, google, bucket).run(photo.id, uuid.uuid4()) == "claim_lost"
    assert google.media_call_log == []
    row = await _row(db_session, photo.id)
    assert row.status == "UPLOADING" and row.attempt_count == 1


@pytest.mark.parametrize(
    "marker, attempts, outcome",
    [
        (True, 1, "UNKNOWN"),   # the create may have been sent: never re-sent automatically
        (False, 1, "QUEUED"),   # nothing was created: safe to run again
        (False, 3, "FAILED"),   # ...unless its attempts are used up
    ],
)
async def test_stale_claims_are_taken_over(db_session, google, bucket, marker, attempts, outcome):
    _, photo, _ = await _queued(db_session, google, bucket)
    token = uuid.uuid4()
    row = await _row(db_session, photo.id)
    row.status, row.claim_token, row.attempt_count = "UPLOADING", token, attempts
    row.claimed_at = utcnow() - timedelta(hours=1)
    row.google_create_started_at = utcnow() - timedelta(hours=1) if marker else None
    await db_session.commit()
    repo = GmbLocationPhotoRepository(db_session)
    assert (photo.id, token) in await repo.list_stale(ttl=timedelta(seconds=300), limit=100)
    assert await repo.takeover_stale(photo.id, old_token=token, max_attempts=3) == outcome
    row = await _row(db_session, photo.id)
    assert row.status == outcome and row.claim_token is None
    assert await repo.takeover_stale(photo.id, old_token=token, max_attempts=3) is None  # once only


# ======================================================================
# retention
# ======================================================================
async def test_google_names_are_cleared_after_the_content_window(db_session, google, bucket):
    _, photo, _ = await _queued(db_session, google, bucket)
    row = await _row(db_session, photo.id)
    row.status, row.google_media_name = "PUBLISHED", "accounts/1/locations/2/media/m"
    row.published_at = utcnow() - timedelta(days=31)
    row.google_content_expires_at = utcnow() - timedelta(days=1)
    await db_session.commit()
    assert await GmbLocationPhotoRepository(db_session).clear_expired_google_content(now=utcnow(), limit=100) >= 1
    row = await _row(db_session, photo.id)
    assert row.status == "PUBLISHED" and row.google_media_name is None and row.google_content_expires_at is None


async def test_local_copies_expire_only_once_published_or_removed(db_session, google, bucket):
    repo = GmbLocationPhotoRepository(db_session)
    old = utcnow() - timedelta(days=40)
    loc, published, _ = await _queued(db_session, google, bucket, status="PUBLISHED", published_at=old)
    _, removed, _ = await _queued(db_session, google, bucket, location=loc, status="REMOVED", removed_at=old)
    _, failed, _ = await _queued(db_session, google, bucket, location=loc, status="FAILED")
    _, fresh, _ = await _queued(db_session, google, bucket, location=loc, status="PUBLISHED", published_at=utcnow())
    expired = {p.id for p in await repo.list_local_copies_expired(cutoff=utcnow() - timedelta(days=30), limit=1000)}
    assert {published.id, removed.id} <= expired
    assert not ({failed.id, fresh.id} & expired)


# ======================================================================
# run_once (committed data, like test_gmb_audit_worker.py)
# ======================================================================
@pytest_asyncio.fixture
async def committed(google, bucket):
    created = []

    async def _make(**over):
        user_id = uuid.uuid4()
        now = datetime.now(timezone.utc)
        resource = f"accounts/1/locations/{uuid.uuid4().hex[:8]}"
        async with database.session_scope() as session:
            account = await GmbAccountRepository(session).upsert_by_google_user_id(
                user_id=user_id, google_user_id=f"g-{uuid.uuid4().hex[:8]}", access_token="tok", refresh_token="ref",
                token_expires_at=now + timedelta(hours=1), scope="https://www.googleapis.com/auth/business.manage", email=None,
            )
            location = await GmbLocationRepository(session).upsert(
                gmb_account_id=account.id, google_account_resource="accounts/1", google_location_resource=resource,
                display_name="Skyra", address=None, is_verified=True, synced_at=now, content_expires_at=now + timedelta(days=20),
            )
            location.enabled = True
            photo_id = uuid.uuid4()
            key = f"{location.id}/{photo_id}.jpg"
            await bucket.store(key=key, data=make_image(800, 600), content_type="image/jpeg")
            fields = dict(
                id=photo_id, gmb_location_id=location.id, uploaded_by_user_id=user_id, category="EXTERIOR",
                status="QUEUED", object_key=key, content_sha256=uuid.uuid4().hex * 2, width=800, height=600,
                size_bytes=1, attempt_count=0,
            )
            session.add(GmbLocationPhoto(**{**fields, **over}))
            created.append((account.id, location.id))
        return photo_id

    yield _make
    async with database.session_scope() as session:
        for account_id, location_id in created:
            await session.execute(delete(GmbLocation).where(GmbLocation.id == location_id))  # cascades to photos
            await session.execute(delete(GmbAccount).where(GmbAccount.id == account_id))
    await database.dispose()


async def _status(photo_id) -> str:
    async with database.session_scope() as session:
        return (await session.get(GmbLocationPhoto, photo_id)).status


async def test_run_once_uploads_due_photos_when_enabled(committed, google, bucket):
    photo_id = await committed()
    store = LocationPhotoStore(get_settings(), storage=bucket)
    await location_photo_worker.run_once(settings=settings_with(gmb_location_photos_enabled=True, gmb_location_photo_batch_size=500),
                                         google=google, store=store)
    assert await _status(photo_id) == "PUBLISHED"


async def test_run_once_makes_no_google_call_while_disabled(committed, google, bucket):
    photo_id = await committed()
    store = LocationPhotoStore(get_settings(), storage=bucket)
    await location_photo_worker.run_once(settings=settings_with(gmb_location_photos_enabled=False), google=google, store=store)
    assert await _status(photo_id) == "QUEUED"
    assert google.media_call_log == []


# ======================================================================
# MEDIUM-1: a private-copy delete counts only when the object is CONFIRMED gone
# ======================================================================
def _store(bucket, **kw) -> LocationPhotoStore:
    return LocationPhotoStore(get_settings(), storage=bucket, **kw)


async def _stored(bucket) -> str:
    key = f"{uuid.uuid4()}/{uuid.uuid4()}.jpg"
    await bucket.store(key=key, data=b"jpeg", content_type="image/jpeg")
    return key


async def test_a_delete_is_confirmed_only_when_the_object_is_absent_afterwards(bucket):
    key = await _stored(bucket)
    assert await _store(bucket).delete(key=key) is True
    assert key not in bucket.objects
    assert await _store(bucket).delete(key=key) is True  # idempotent: already absent = confirmed


async def test_a_delete_that_returns_normally_but_leaves_the_object_is_not_confirmed(bucket):
    key = await _stored(bucket)
    bucket.delete_is_noop = True
    assert await _store(bucket).delete(key=key) is False
    assert key in bucket.objects


async def test_a_delete_that_raises_is_decided_by_the_existence_check(bucket):
    key = await _stored(bucket)
    bucket.delete_raises = True
    assert await _store(bucket).delete(key=key) is False  # still there
    bucket.objects.pop(key)
    assert await _store(bucket).delete(key=key) is True  # absent anyway: confirmed


@pytest.mark.parametrize("answer", [None, RuntimeError("minio down: secret"), "hang"])
async def test_an_undetermined_existence_check_is_not_a_confirmed_delete(bucket, answer):
    key = await _stored(bucket)
    bucket.exists_answer = answer
    assert await _store(bucket, verify_timeout_seconds=0.05).delete(key=key) is False


async def test_a_key_of_another_shape_is_never_touched(bucket):
    for key in ("thumbnails/x.jpg", "../x.jpg", f"{uuid.uuid4()}/{uuid.uuid4()}.png"):
        bucket.objects[key] = b"other"
        assert await _store(bucket).delete(key=key) is False
        assert key in bucket.objects and key not in bucket.deleted


async def _object_key(photo_id):
    async with database.session_scope() as session:
        return (await session.get(GmbLocationPhoto, photo_id)).object_key


async def test_retention_keeps_the_reference_until_the_delete_is_confirmed_then_retries(committed, bucket, caplog):
    import logging

    old = utcnow() - timedelta(days=40)
    photo_id = await committed(status="PUBLISHED", published_at=old)
    key = await _object_key(photo_id)
    settings = settings_with(gmb_location_photos_enabled=False)
    store = _store(bucket)

    bucket.delete_is_noop = True  # first tick: the delete "succeeds" but the object stays
    with caplog.at_level(logging.WARNING):
        cleared, deleted = await location_photo_worker.run_retention(settings=settings, store=store)
    assert deleted == 0 and await _object_key(photo_id) == key and key in bucket.objects
    failures = [r for r in caplog.records if r.getMessage() == "gmb_photo.local_copy_delete_unconfirmed"]
    assert [r.photo_id for r in failures] == [str(photo_id)] and failures[0].operation == "retention"
    assert all(key not in str(vars(r)) for r in caplog.records)  # the private key is never logged

    bucket.exists_answer = None  # second tick: storage can't say -> still kept
    bucket.delete_is_noop = False
    bucket.objects[key] = b"jpeg"
    assert (await location_photo_worker.run_retention(settings=settings, store=store))[1] == 0
    assert await _object_key(photo_id) == key

    bucket.exists_answer = "real"  # third tick: confirmed -> the reference is cleared
    assert (await location_photo_worker.run_retention(settings=settings, store=store))[1] == 1
    assert await _object_key(photo_id) is None and key not in bucket.objects
    assert (await location_photo_worker.run_retention(settings=settings, store=store))[1] == 0  # nothing left


async def test_retention_never_touches_a_copy_that_is_not_due(committed, bucket):
    photo_id = await committed(status="PUBLISHED", published_at=utcnow() - timedelta(days=1))
    key = await _object_key(photo_id)
    await location_photo_worker.run_retention(settings=settings_with(gmb_location_photos_enabled=False), store=_store(bucket))
    assert await _object_key(photo_id) == key and key in bucket.objects and key not in bucket.deleted
