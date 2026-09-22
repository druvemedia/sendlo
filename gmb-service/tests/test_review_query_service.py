"""Service-layer tests for `ReviewQueryService` — ownership/tenant
isolation is the core thing under test here (§29 of the Phase 2 spec).
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import get_settings
from app.models.enums import ReviewSyncStatus
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_reply_generation_attempt_repository import (
    GmbReplyGenerationAttemptRepository,
)
from app.repositories.gmb_review_repository import GmbReviewRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.location_service import LocationService
from app.services.oauth_service import GmbOAuthService
from app.services.review_query_service import ReviewQueryService
from sendlo_shared.exceptions import ConflictException, NotFoundException
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio


async def _enabled_location_with_review(db_session, user_id):
    client = FakeGoogleBusinessProfileClient()
    settings = get_settings()
    oauth_service = GmbOAuthService(
        settings=settings,
        oauth_state_repo=OAuthStateRepository(db_session),
        gmb_account_repo=GmbAccountRepository(db_session),
        google_client=client,
    )
    url = await oauth_service.create_connect_request(user_id=user_id)
    state = url.split("state=")[1]
    account = await oauth_service.handle_callback(code="auth-code", state=state)

    location_service = LocationService(
        settings=settings,
        gmb_account_repo=GmbAccountRepository(db_session),
        gmb_location_repo=GmbLocationRepository(db_session),
        google_client=client,
        oauth_service=oauth_service,
    )
    locations = await location_service.discover_locations(user_id=user_id, account_id=account.id)
    location = await location_service.enable_location(user_id=user_id, location_id=locations[0].id)

    review_repo = GmbReviewRepository(db_session)
    now = datetime.now(timezone.utc)
    review, _, _ = await review_repo.upsert_from_google(
        gmb_location_id=location.id,
        google_review_id="rev-1",
        google_review_resource=f"{location.google_location_resource}/reviews/rev-1",
        reviewer_display_name="Jane D.",
        reviewer_profile_photo_url=None,
        reviewer_anonymous=False,
        star_rating=5,
        comment="Great!",
        google_create_time=now,
        google_update_time=now,
        google_reply_comment=None,
        google_reply_update_time=None,
        google_reply_state=None,
        google_policy_violation=None,
        google_review_reply_url=None,
        last_synced_at=now,
        content_retention_expires_at=now + timedelta(days=30),
    )
    return location, review


def _make_service(db_session) -> ReviewQueryService:
    return ReviewQueryService(
        location_repo=GmbLocationRepository(db_session),
        review_repo=GmbReviewRepository(db_session),
        account_repo=GmbAccountRepository(db_session),
        attempt_repo=GmbReplyGenerationAttemptRepository(db_session),
    )


async def test_owner_can_list_own_location_reviews(db_session):
    owner_id = uuid.uuid4()
    location, review = await _enabled_location_with_review(db_session, owner_id)
    service = _make_service(db_session)

    reviews, total, current_attempts = await service.list_for_location(
        user_id=owner_id, location_id=location.id, offset=0, limit=20
    )

    assert total == 1
    assert reviews[0].id == review.id
    assert current_attempts == {}  # no reply generated yet for this review


async def test_other_user_cannot_list_reviews_for_someone_elses_location(db_session):
    owner_id = uuid.uuid4()
    location, _review = await _enabled_location_with_review(db_session, owner_id)
    service = _make_service(db_session)

    with pytest.raises(NotFoundException):
        await service.list_for_location(user_id=uuid.uuid4(), location_id=location.id, offset=0, limit=20)


async def test_owner_can_get_own_review(db_session):
    owner_id = uuid.uuid4()
    _location, review = await _enabled_location_with_review(db_session, owner_id)
    service = _make_service(db_session)

    fetched, current_attempt = await service.get(user_id=owner_id, review_id=review.id)

    assert fetched.id == review.id
    assert current_attempt is None  # no reply generated yet for this review


async def test_other_user_cannot_get_someone_elses_review(db_session):
    owner_id = uuid.uuid4()
    _location, review = await _enabled_location_with_review(db_session, owner_id)
    service = _make_service(db_session)

    with pytest.raises(NotFoundException):
        await service.get(user_id=uuid.uuid4(), review_id=review.id)


async def test_owner_can_request_sync_for_own_location(db_session):
    """GMB-HARDEN-I1 Phase 2, case 1 (eligible first sync): PENDING + next_review_sync_at, together."""
    owner_id = uuid.uuid4()
    location, _review = await _enabled_location_with_review(db_session, owner_id)
    service = _make_service(db_session)

    updated = await service.request_sync(user_id=owner_id, location_id=location.id)

    assert updated.next_review_sync_at is not None
    assert updated.next_review_sync_at <= datetime.now(timezone.utc)
    assert updated.review_sync_status == ReviewSyncStatus.PENDING


async def test_other_user_cannot_request_sync_for_someone_elses_location(db_session):
    owner_id = uuid.uuid4()
    location, _review = await _enabled_location_with_review(db_session, owner_id)
    service = _make_service(db_session)

    with pytest.raises(NotFoundException):
        await service.request_sync(user_id=uuid.uuid4(), location_id=location.id)


@pytest.mark.parametrize("prior_status", [ReviewSyncStatus.OK, ReviewSyncStatus.PARTIAL, ReviewSyncStatus.FAILED])
async def test_requesting_sync_on_an_already_synced_location_returns_it_to_pending(db_session, prior_status):
    """Cases 2-4: an eligible location already carrying a TERMINAL status (as the worker itself would
    leave it) goes back to PENDING on a fresh manual queue — this is the entire point of the phase: an
    already-synced location can be observed as "queued again", not just a never-synced one."""
    owner_id = uuid.uuid4()
    location, _review = await _enabled_location_with_review(db_session, owner_id)
    now = datetime.now(timezone.utc)
    await GmbLocationRepository(db_session).save_review_sync_result(
        location, status=prior_status, error="prior error" if prior_status == ReviewSyncStatus.FAILED else None,
        synced_at=now, next_sync_at=now + timedelta(minutes=30),
    )
    assert location.review_sync_status == prior_status  # arrange sanity check
    service = _make_service(db_session)

    updated = await service.request_sync(user_id=owner_id, location_id=location.id)

    assert updated.review_sync_status == ReviewSyncStatus.PENDING
    assert updated.next_review_sync_at <= datetime.now(timezone.utc)


async def test_request_sync_does_not_touch_last_review_sync_at_or_error(db_session):
    """Case 11: queueing writes ONLY `next_review_sync_at` and `review_sync_status` — whatever
    `last_review_sync_at`/`last_review_sync_error` already held (here, from a prior FAILED pass) must
    come through queueing completely unchanged; those two fields belong solely to the worker's own
    terminal write (`ReviewSyncService.sync_location`), never to `request_sync`."""
    owner_id = uuid.uuid4()
    location, _review = await _enabled_location_with_review(db_session, owner_id)
    synced_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    await GmbLocationRepository(db_session).save_review_sync_result(
        location, status=ReviewSyncStatus.FAILED, error="a prior, specific error", synced_at=synced_at,
        next_sync_at=synced_at + timedelta(minutes=30),
    )
    before_synced_at, before_error = location.last_review_sync_at, location.last_review_sync_error
    service = _make_service(db_session)

    updated = await service.request_sync(user_id=owner_id, location_id=location.id)

    assert updated.last_review_sync_at == before_synced_at == synced_at
    assert updated.last_review_sync_error == before_error == "a prior, specific error"
    assert updated.review_sync_status == ReviewSyncStatus.PENDING  # only this, and next_review_sync_at, moved


async def test_requesting_sync_twice_is_harmless(db_session):
    """An already-PENDING location queued again is a harmless no-op re-write, not an error."""
    owner_id = uuid.uuid4()
    location, _review = await _enabled_location_with_review(db_session, owner_id)
    service = _make_service(db_session)

    first = await service.request_sync(user_id=owner_id, location_id=location.id)
    second = await service.request_sync(user_id=owner_id, location_id=location.id)

    assert first.review_sync_status == ReviewSyncStatus.PENDING
    assert second.review_sync_status == ReviewSyncStatus.PENDING
    assert second.next_review_sync_at >= first.next_review_sync_at


async def test_disabled_location_cannot_be_queued(db_session):
    """Case 5: the eligibility gate's `enabled` check — 409, no mutation."""
    owner_id = uuid.uuid4()
    location, _review = await _enabled_location_with_review(db_session, owner_id)
    await GmbLocationRepository(db_session).set_enabled(location, enabled=False)
    before_next, before_status = location.next_review_sync_at, location.review_sync_status
    service = _make_service(db_session)

    with pytest.raises(ConflictException):
        await service.request_sync(user_id=owner_id, location_id=location.id)

    assert location.next_review_sync_at == before_next
    assert location.review_sync_status == before_status


async def test_disconnected_account_location_cannot_be_queued(db_session):
    """Case 6: the eligibility gate's `account.connected` check — 409, no mutation."""
    owner_id = uuid.uuid4()
    location, _review = await _enabled_location_with_review(db_session, owner_id)
    account_repo = GmbAccountRepository(db_session)
    account = await account_repo.get_by_id(location.gmb_account_id)
    await account_repo.disconnect(account)
    before_next, before_status = location.next_review_sync_at, location.review_sync_status
    service = _make_service(db_session)

    with pytest.raises(ConflictException):
        await service.request_sync(user_id=owner_id, location_id=location.id)

    assert location.next_review_sync_at == before_next
    assert location.review_sync_status == before_status


async def test_missing_google_location_resource_cannot_be_queued(db_session):
    """Case 7: the eligibility gate's `google_location_resource is not None` check — 409, no mutation.
    Mirrors an expired-Content location (the resource cleared by retention, row otherwise intact)."""
    owner_id = uuid.uuid4()
    location, _review = await _enabled_location_with_review(db_session, owner_id)
    location.google_location_resource = None
    await db_session.flush()
    before_next, before_status = location.next_review_sync_at, location.review_sync_status
    service = _make_service(db_session)

    with pytest.raises(ConflictException):
        await service.request_sync(user_id=owner_id, location_id=location.id)

    assert location.next_review_sync_at == before_next
    assert location.review_sync_status == before_status


async def test_ineligible_location_error_message_names_no_internal_reason(db_session):
    """The task's exact required copy — one generic message, no per-gate discrimination."""
    owner_id = uuid.uuid4()
    location, _review = await _enabled_location_with_review(db_session, owner_id)
    location.google_location_resource = None
    await db_session.flush()
    service = _make_service(db_session)

    with pytest.raises(ConflictException) as exc_info:
        await service.request_sync(user_id=owner_id, location_id=location.id)

    assert str(exc_info.value) == "This location can't be synced right now"
    assert exc_info.value.error_code == "CONFLICT"
    assert exc_info.value.status_code == 409
