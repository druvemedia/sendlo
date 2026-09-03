"""Service-layer tests for `CollectorService` — the public review flow and
its server-owned state machine, plus the outbox rows it enqueues.

Run against the real migrated `review` schema via the rollback
`db_session` fixture; no HTTP, no Redis.
"""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.core.exceptions import CampaignInactiveError, SessionExpiredError
from app.models.enums import ReviewRoute, SessionState
from app.models.review_outbox import ReviewOutbox
from app.repositories.business_repository import BusinessRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.location_repository import LocationRepository
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from app.services.business_service import BusinessService
from app.services.campaign_service import CampaignService
from app.services.collector_service import CollectorService
from app.services.location_service import LocationService
from sendlo_shared.exceptions import ConflictException, NotFoundException
from sendlo_shared.utils import utcnow

pytestmark = pytest.mark.asyncio


def _collector(db):
    return CollectorService(
        settings=get_settings(),
        campaign_repo=CampaignRepository(db),
        location_repo=LocationRepository(db),
        business_repo=BusinessRepository(db),
        session_repo=ReviewSessionRepository(db),
        outbox_repo=ReviewOutboxRepository(db),
    )


async def _seed_campaign(db, *, active=True, google_review_url="https://g.page/skyra"):
    user_id = uuid.uuid4()
    biz = await BusinessService(business_repo=BusinessRepository(db)).create(
        user_id=user_id, name="Skyra", niche="Salon"
    )
    loc = await LocationService(
        business_repo=BusinessRepository(db), location_repo=LocationRepository(db)
    ).create(user_id=user_id, business_id=biz.id, name="Vashi", google_review_url=google_review_url)
    campaign_s = CampaignService(
        settings=get_settings(),
        business_repo=BusinessRepository(db),
        location_repo=LocationRepository(db),
        campaign_repo=CampaignRepository(db),
    )
    campaign = await campaign_s.create(user_id=user_id, location_id=loc.id, name="Reception QR")
    if not active:
        await campaign_s.set_active(user_id=user_id, campaign_id=campaign.id, is_active=False)
    return biz, loc, campaign


async def _outbox_events(db, campaign_id):
    """Outbox rows for one campaign, oldest first. Scoped to the campaign
    because other test modules commit rows to this table (the API/worker
    suites) — a bare `SELECT *` would see their leftovers."""
    stmt = (
        select(ReviewOutbox)
        .where(ReviewOutbox.payload["campaign_id"].astext == str(campaign_id))
        .order_by(ReviewOutbox.created_at)
    )
    return list(await db.scalars(stmt))


async def test_view_page_resolves_and_enqueues_page_viewed(db_session):
    biz, loc, campaign = await _seed_campaign(db_session)
    ctx = await _collector(db_session).view_page(
        campaign.public_token, device="mobile", referrer=None, ip="203.0.113.9"
    )

    assert ctx.business.id == biz.id and ctx.location.id == loc.id
    rows = await _outbox_events(db_session, campaign.id)
    assert [r.event_name for r in rows] == ["review.page_viewed"]
    assert rows[0].payload["business_id"] == str(biz.id)
    assert rows[0].payload["campaign_id"] == str(campaign.id)


async def test_unknown_token_is_404_and_inactive_is_410(db_session):
    _, _, campaign = await _seed_campaign(db_session, active=False)
    collector = _collector(db_session)

    with pytest.raises(NotFoundException):
        await collector.view_page("does-not-exist", device=None, referrer=None, ip=None)
    with pytest.raises(CampaignInactiveError):
        await collector.view_page(campaign.public_token, device=None, referrer=None, ip=None)


async def test_full_flow_high_rating_routes_to_google(db_session):
    biz, loc, campaign = await _seed_campaign(db_session)
    collector = _collector(db_session)

    _, session = await collector.start_session(
        campaign.public_token, device="mobile", referrer=None, ip="203.0.113.1"
    )
    assert session.state is SessionState.STARTED

    outcome = await collector.submit_rating(
        campaign.public_token, session_token=session.session_token, rating=5
    )
    assert outcome.session.state is SessionState.RATED
    assert outcome.session.route is ReviewRoute.GOOGLE
    assert outcome.google_review_url == "https://g.page/skyra"

    rows = await _outbox_events(db_session, campaign.id)
    assert [r.event_name for r in rows] == [
        "review.session_started",
        "review.rating_selected",
    ]
    rating_evt = rows[-1].payload
    assert rating_evt["rating"] == 5
    assert rating_evt["route"] == "GOOGLE"
    assert rating_evt["session_id"] == str(session.id)
    assert rating_evt["business_id"] == str(biz.id)


async def test_low_rating_routes_to_private_and_withholds_google_url(db_session):
    _, _, campaign = await _seed_campaign(db_session)
    collector = _collector(db_session)
    _, session = await collector.start_session(
        campaign.public_token, device=None, referrer=None, ip=None
    )

    outcome = await collector.submit_rating(
        campaign.public_token, session_token=session.session_token, rating=2
    )
    assert outcome.session.route is ReviewRoute.PRIVATE
    assert outcome.google_review_url is None


async def test_second_rating_for_a_session_is_rejected(db_session):
    _, _, campaign = await _seed_campaign(db_session)
    collector = _collector(db_session)
    _, session = await collector.start_session(
        campaign.public_token, device=None, referrer=None, ip=None
    )
    await collector.submit_rating(
        campaign.public_token, session_token=session.session_token, rating=2
    )

    # The client cannot re-POST a different rating to jump the state machine.
    with pytest.raises(ConflictException):
        await collector.submit_rating(
            campaign.public_token, session_token=session.session_token, rating=5
        )


async def test_rating_rejects_session_from_a_different_campaign(db_session):
    _, _, campaign_a = await _seed_campaign(db_session)
    _, _, campaign_b = await _seed_campaign(db_session)
    collector = _collector(db_session)
    _, session_a = await collector.start_session(
        campaign_a.public_token, device=None, referrer=None, ip=None
    )

    with pytest.raises(NotFoundException):
        await collector.submit_rating(
            campaign_b.public_token, session_token=session_a.session_token, rating=5
        )


async def test_expired_session_is_410(db_session):
    _, _, campaign = await _seed_campaign(db_session)
    collector = _collector(db_session)
    _, session = await collector.start_session(
        campaign.public_token, device=None, referrer=None, ip=None
    )
    session.expires_at = utcnow() - timedelta(minutes=1)
    await db_session.flush()

    with pytest.raises(SessionExpiredError):
        await collector.submit_rating(
            campaign.public_token, session_token=session.session_token, rating=5
        )
