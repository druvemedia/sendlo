"""Service-layer tests for `ReviewQueryService` — ownership/tenant
isolation is the core thing under test here (§29 of the Phase 2 spec).
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import get_settings
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_review_repository import GmbReviewRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.location_service import LocationService
from app.services.oauth_service import GmbOAuthService
from app.services.review_query_service import ReviewQueryService
from sendlo_shared.exceptions import NotFoundException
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
        location_repo=GmbLocationRepository(db_session), review_repo=GmbReviewRepository(db_session)
    )


async def test_owner_can_list_own_location_reviews(db_session):
    owner_id = uuid.uuid4()
    location, review = await _enabled_location_with_review(db_session, owner_id)
    service = _make_service(db_session)

    reviews, total = await service.list_for_location(user_id=owner_id, location_id=location.id, offset=0, limit=20)

    assert total == 1
    assert reviews[0].id == review.id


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

    fetched = await service.get(user_id=owner_id, review_id=review.id)

    assert fetched.id == review.id


async def test_other_user_cannot_get_someone_elses_review(db_session):
    owner_id = uuid.uuid4()
    _location, review = await _enabled_location_with_review(db_session, owner_id)
    service = _make_service(db_session)

    with pytest.raises(NotFoundException):
        await service.get(user_id=uuid.uuid4(), review_id=review.id)


async def test_owner_can_request_sync_for_own_location(db_session):
    owner_id = uuid.uuid4()
    location, _review = await _enabled_location_with_review(db_session, owner_id)
    service = _make_service(db_session)

    updated = await service.request_sync(user_id=owner_id, location_id=location.id)

    assert updated.next_review_sync_at is not None
    assert updated.next_review_sync_at <= datetime.now(timezone.utc)


async def test_other_user_cannot_request_sync_for_someone_elses_location(db_session):
    owner_id = uuid.uuid4()
    location, _review = await _enabled_location_with_review(db_session, owner_id)
    service = _make_service(db_session)

    with pytest.raises(NotFoundException):
        await service.request_sync(user_id=uuid.uuid4(), location_id=location.id)
