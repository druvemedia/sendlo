"""Service-layer tests for `HandoffService` (RC-5) — copy + Google redirect.

Run against the real migrated `review` schema via the rollback
`db_session` fixture. No HTTP. One concurrency test uses two independent
committed sessions.
"""

import asyncio
import inspect
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.config import get_settings
from app.core.exceptions import CampaignInactiveError, SessionExpiredError
from app.db.session import database
from app.models.review_handoff import ReviewHandoff
from app.models.review_outbox import ReviewOutbox
from app.repositories.review_handoff_repository import ReviewHandoffRepository
from app.services.review_handoff_service import HandoffService
from sendlo_shared.exceptions import ConflictException, NotFoundException
from sendlo_shared.utils import utcnow
from tests._rc2_helpers import seed_beauty_salon, seed_business_ready, seed_google_session
from tests._rc4_helpers import RaisingGenerator
from tests._rc5_helpers import (
    drive_to_review_generated,
    edit_current_review,
    make_handoff_service,
    regenerate_current,
)

pytestmark = pytest.mark.asyncio


async def _seed(db, *, enabled=("haircut", "nails")):
    niche, services = await seed_beauty_salon(db)
    biz, loc, campaign = await seed_business_ready(
        db, niche_id=niche.id, enabled_service_ids=[services[s].id for s in enabled]
    )
    return biz, loc, campaign, services


async def _outbox(db, campaign_id, name):
    return list(
        await db.scalars(
            select(ReviewOutbox)
            .where(
                ReviewOutbox.payload["campaign_id"].astext == str(campaign_id),
                ReviewOutbox.event_name == name,
            )
            .order_by(ReviewOutbox.created_at)
        )
    )


# ----------------------------------------------------------------------
# Copy
# ----------------------------------------------------------------------
async def test_copy_happy_path(db_session):
    biz, loc, campaign, services = await _seed(db_session)
    session = await drive_to_review_generated(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    result = await make_handoff_service(db_session).mark_copied(
        campaign.public_token, session_token=session.session_token
    )
    assert result.source == "GENERATED"
    assert result.effective_text  # the generated text
    row = await ReviewHandoffRepository(db_session).get_by_session_id(session.id)
    assert row is not None
    assert row.copy_count == 1
    assert row.copied_at is not None
    assert row.business_id == biz.id and row.campaign_id == campaign.id
    events = await _outbox(db_session, campaign.id, "review.review_copied")
    assert len(events) == 1
    p = events[0].payload
    assert p["source"] == "GENERATED"
    assert p["copy_count"] == 1
    assert p["effective_text_length"] == len(result.effective_text)
    assert "effective_text" not in p and "text" not in p


async def test_copy_uses_edited_text_when_present(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_generated(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    await edit_current_review(db_session, campaign, session, "  My shorter edited review.  ")
    result = await make_handoff_service(db_session).mark_copied(
        campaign.public_token, session_token=session.session_token
    )
    assert result.source == "EDITED"
    assert result.effective_text == "My shorter edited review."


async def test_copy_twice_bumps_count_keeps_first_timestamp_one_row_two_events(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_generated(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    svc = make_handoff_service(db_session)
    first = await svc.mark_copied(campaign.public_token, session_token=session.session_token)
    first_copied_at = first.row.copied_at
    again = await svc.mark_copied(campaign.public_token, session_token=session.session_token)
    assert again.row.copy_count == 2
    assert again.row.copied_at == first_copied_at  # immutable
    assert again.row.last_copied_at >= first_copied_at
    rows = list(
        await db_session.scalars(
            select(ReviewHandoff).where(ReviewHandoff.session_id == session.id)
        )
    )
    assert len(rows) == 1
    assert len(await _outbox(db_session, campaign.id, "review.review_copied")) == 2


async def test_copy_after_regenerate_tracks_new_current(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_generated(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    from app.repositories.generated_review_repository import GeneratedReviewRepository

    first_current = await GeneratedReviewRepository(db_session).get_current(session.id)
    await regenerate_current(db_session, campaign, session)
    new_current = await GeneratedReviewRepository(db_session).get_current(session.id)
    assert new_current.id != first_current.id

    await make_handoff_service(db_session).mark_copied(
        campaign.public_token, session_token=session.session_token
    )
    row = await ReviewHandoffRepository(db_session).get_by_session_id(session.id)
    assert row.copied_generated_review_id == new_current.id
    ev = (await _outbox(db_session, campaign.id, "review.review_copied"))[0]
    assert ev.payload["generated_review_id"] == str(new_current.id)


async def test_copy_rejected_for_private_route(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await seed_google_session(db_session, campaign, rating=2)  # PRIVATE
    with pytest.raises(ConflictException):
        await make_handoff_service(db_session).mark_copied(
            campaign.public_token, session_token=session.session_token
        )
    assert await ReviewHandoffRepository(db_session).get_by_session_id(session.id) is None


async def test_copy_rejected_wrong_state(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await seed_google_session(db_session, campaign, rating=5)  # RATED, no words
    with pytest.raises(ConflictException):
        await make_handoff_service(db_session).mark_copied(
            campaign.public_token, session_token=session.session_token
        )


async def test_copy_rejected_when_no_generated_review(db_session):
    from tests._rc4_helpers import drive_to_review_collected

    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )  # REVIEW_COLLECTED but never generated
    with pytest.raises(ConflictException):
        await make_handoff_service(db_session).mark_copied(
            campaign.public_token, session_token=session.session_token
        )
    assert await ReviewHandoffRepository(db_session).get_by_session_id(session.id) is None


async def test_copy_rejected_when_only_failed_generation(db_session):
    from tests._rc4_helpers import drive_to_review_collected, make_service

    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    from sendlo_shared.exceptions import ExternalServiceException

    with pytest.raises(ExternalServiceException):
        await make_service(db_session, generator=RaisingGenerator(RuntimeError("boom"))).generate(
            campaign.public_token, session_token=session.session_token, regenerate=False
        )
    with pytest.raises(ConflictException):
        await make_handoff_service(db_session).mark_copied(
            campaign.public_token, session_token=session.session_token
        )


async def test_copy_unknown_token_and_session(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_generated(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    svc = make_handoff_service(db_session)
    with pytest.raises(NotFoundException):
        await svc.mark_copied("nope-not-real", session_token=session.session_token)
    with pytest.raises(NotFoundException):
        await svc.mark_copied(campaign.public_token, session_token="nope")


async def test_copy_expired_and_inactive(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_generated(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    session.expires_at = utcnow() - timedelta(minutes=1)
    await db_session.flush()
    with pytest.raises(SessionExpiredError):
        await make_handoff_service(db_session).mark_copied(
            campaign.public_token, session_token=session.session_token
        )

    fresh = await drive_to_review_generated(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    campaign.is_active = False
    await db_session.flush()
    with pytest.raises(CampaignInactiveError):
        await make_handoff_service(db_session).mark_copied(
            campaign.public_token, session_token=fresh.session_token
        )


# ----------------------------------------------------------------------
# Redirect
# ----------------------------------------------------------------------
async def test_redirect_happy_path_uses_location_url(db_session):
    biz, loc, campaign, services = await _seed(db_session)
    session = await drive_to_review_generated(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    result = await make_handoff_service(db_session).mark_redirected(
        campaign.public_token, session_token=session.session_token
    )
    assert result.google_review_url == loc.google_review_url  # "https://g.page/skyra"
    row = await ReviewHandoffRepository(db_session).get_by_session_id(session.id)
    assert row.redirect_count == 1
    assert row.redirected_at is not None
    assert row.google_review_url == loc.google_review_url
    events = await _outbox(db_session, campaign.id, "review.google_redirected")
    assert len(events) == 1
    assert "google_review_url" not in events[0].payload and "url" not in events[0].payload
    assert events[0].payload["redirect_count"] == 1


async def test_redirect_campaign_override_wins(db_session):
    _, loc, campaign, services = await _seed(db_session)
    campaign.google_review_url = "https://g.page/override"
    await db_session.flush()
    session = await drive_to_review_generated(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    result = await make_handoff_service(db_session).mark_redirected(
        campaign.public_token, session_token=session.session_token
    )
    assert result.google_review_url == "https://g.page/override"


async def test_redirect_rejected_when_no_url_configured(db_session):
    _, loc, campaign, services = await _seed(db_session)
    loc.google_review_url = None
    await db_session.flush()
    session = await drive_to_review_generated(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    with pytest.raises(ConflictException):
        await make_handoff_service(db_session).mark_redirected(
            campaign.public_token, session_token=session.session_token
        )
    assert await ReviewHandoffRepository(db_session).get_by_session_id(session.id) is None


async def test_redirect_twice_snapshot_immutable(db_session):
    _, loc, campaign, services = await _seed(db_session)
    session = await drive_to_review_generated(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    svc = make_handoff_service(db_session)
    first = await svc.mark_redirected(campaign.public_token, session_token=session.session_token)
    # change the campaign URL between calls — the snapshot must not move
    campaign.google_review_url = "https://g.page/changed-later"
    await db_session.flush()
    again = await svc.mark_redirected(campaign.public_token, session_token=session.session_token)
    assert again.row.redirect_count == 2
    assert again.row.google_review_url == first.row.google_review_url == loc.google_review_url
    assert again.google_review_url == loc.google_review_url
    assert len(await _outbox(db_session, campaign.id, "review.google_redirected")) == 2


async def test_redirect_rejected_private_wrong_state_no_review(db_session):
    _, _, campaign, services = await _seed(db_session)
    priv = await seed_google_session(db_session, campaign, rating=2)
    with pytest.raises(ConflictException):
        await make_handoff_service(db_session).mark_redirected(
            campaign.public_token, session_token=priv.session_token
        )
    rated = await seed_google_session(db_session, campaign, rating=5)
    with pytest.raises(ConflictException):
        await make_handoff_service(db_session).mark_redirected(
            campaign.public_token, session_token=rated.session_token
        )


# ----------------------------------------------------------------------
# Copy + redirect are independent; handoff state
# ----------------------------------------------------------------------
async def test_get_state_progression(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_generated(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    svc = make_handoff_service(db_session)
    s0 = await svc.get_state(campaign.public_token, session_token=session.session_token)
    assert s0.row is None
    assert s0.google_review_url_available is True

    await svc.mark_copied(campaign.public_token, session_token=session.session_token)
    s1 = await svc.get_state(campaign.public_token, session_token=session.session_token)
    assert s1.row.copied_at is not None and s1.row.redirected_at is None

    await svc.mark_redirected(campaign.public_token, session_token=session.session_token)
    s2 = await svc.get_state(campaign.public_token, session_token=session.session_token)
    assert s2.row.redirected_at is not None


async def test_get_state_rejects_wrong_route(db_session):
    _, _, campaign, services = await _seed(db_session)
    priv = await seed_google_session(db_session, campaign, rating=2)
    with pytest.raises(ConflictException):
        await make_handoff_service(db_session).get_state(
            campaign.public_token, session_token=priv.session_token
        )


async def test_redirect_without_copy_is_allowed(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_generated(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    await make_handoff_service(db_session).mark_redirected(
        campaign.public_token, session_token=session.session_token
    )
    row = await ReviewHandoffRepository(db_session).get_by_session_id(session.id)
    assert row.redirect_count == 1 and row.copy_count == 0 and row.copied_at is None


# ----------------------------------------------------------------------
# Concurrency / uniqueness / no generator
# ----------------------------------------------------------------------
@pytest.mark.filterwarnings("ignore::pytest.PytestWarning")
def test_concurrent_copies_do_not_lose_increments():
    """Five concurrent `record_copy` calls on independent committed
    connections → exactly one row, `copy_count == 5` (atomic
    `INSERT … ON CONFLICT DO UPDATE SET copy_count = copy_count + 1`)."""

    async def _impl() -> tuple[int, int]:
        from sqlalchemy import text

        bid = uuid.uuid4()
        sid = uuid.uuid4()
        rcid = uuid.uuid4()
        cid = uuid.uuid4()
        lid = uuid.uuid4()
        gid = uuid.uuid4()
        async with database.session_scope() as s:
            await s.execute(text("""
                INSERT INTO review.businesses (id,user_id,name,is_active,created_at,updated_at)
                VALUES (:b, gen_random_uuid(), 'CC', true, now(), now())"""), {"b": str(bid)})
            await s.execute(text("""
                INSERT INTO review.locations (id,business_id,name,is_active,created_at,updated_at)
                VALUES (:l, :b, 'L', true, now(), now())"""), {"l": str(lid), "b": str(bid)})
            await s.execute(text("""
                INSERT INTO review.campaigns (id,location_id,name,campaign_type,public_token,is_active,settings,created_at,updated_at)
                VALUES (:c, :l, 'C', 'OTHER', :tok, true, '{}', now(), now())"""),
                {"c": str(cid), "l": str(lid), "tok": f"cc-{uuid.uuid4().hex[:10]}"})
            await s.execute(text("""
                INSERT INTO review.review_sessions (id,campaign_id,session_token,state,expires_at,started_at,created_at,updated_at)
                VALUES (:s, :c, :tok, 'REVIEW_COLLECTED', now()+interval '1 day', now(), now(), now())"""),
                {"s": str(sid), "c": str(cid), "tok": f"cc-{uuid.uuid4().hex[:12]}"})
            await s.execute(text("""
                INSERT INTO review.review_collections (id,session_id,campaign_id,location_id,business_id,rating,customer_words,customer_words_char_count,submitted_at,created_at,updated_at)
                VALUES (:rc, :s, :c, :l, :b, 5, 'w', 1, now(), now(), now())"""),
                {"rc": str(rcid), "s": str(sid), "c": str(cid), "l": str(lid), "b": str(bid)})
        await database.dispose()

        ctx = dict(session_id=sid, review_collection_id=rcid, campaign_id=cid,
                   location_id=lid, business_id=bid, rating=5, generated_review_id=gid)

        async def _one():
            async with database.session_scope() as s2:
                await ReviewHandoffRepository(s2).record_copy(at=utcnow(), **ctx)

        await asyncio.gather(*[_one() for _ in range(5)])

        async with database.session_scope() as s3:
            rows = list(await s3.scalars(
                select(ReviewHandoff).where(ReviewHandoff.session_id == sid)
            ))
            out = (len(rows), rows[0].copy_count if rows else -1)
            await s3.execute(text("DELETE FROM review.businesses WHERE id = :b"), {"b": str(bid)})
        await database.dispose()
        return out

    n_rows, count = asyncio.run(_impl())
    assert n_rows == 1
    assert count == 5


async def test_db_unique_session_backstop(db_session):
    biz, loc, campaign, services = await _seed(db_session)
    session = await drive_to_review_generated(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    from app.repositories.review_collection_repository import ReviewCollectionRepository

    rc = await ReviewCollectionRepository(db_session).get_by_session_id(session.id)
    common = dict(
        session_id=session.id, review_collection_id=rc.id, campaign_id=campaign.id,
        location_id=loc.id, business_id=biz.id, rating=5,
    )
    db_session.add(ReviewHandoff(**common))
    await db_session.flush()
    db_session.add(ReviewHandoff(**common))
    with pytest.raises(IntegrityError):
        await db_session.flush()


@pytest.mark.filterwarnings("ignore::pytest.PytestWarning")
def test_handoff_service_has_no_generator_dependency():
    params = inspect.signature(HandoffService.__init__).parameters
    assert "generator" not in params
    assert not any("generat" in p for p in params if p != "generated_review_repo")
