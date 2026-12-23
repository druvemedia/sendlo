"""Phase 1B — the two owner-notification events carry the business owner.

`review.private_feedback_submitted` and `review.review_collected` (event
version 2) name the business owner in `user_id`, so notification-service
can address them. The owner is `review.businesses.user_id` of the business
the campaign resolves to (campaign -> location -> business) — never
client input and never the anonymous customer.

Runs against the real migrated `review` schema via the rollback
`db_session` fixture. No HTTP, no Redis, no broker.
"""

import json
import uuid

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.review_outbox import ReviewOutbox
from app.repositories.business_repository import BusinessRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.location_repository import LocationRepository
from app.repositories.private_feedback_repository import PrivateFeedbackRepository
from app.repositories.review_collection_repository import ReviewCollectionRepository
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from app.repositories.session_questionnaire_repository import SessionQuestionnaireRepository
from app.services.completion_service import CompletionService
from sendlo_shared.event_bus import EVENT_REGISTRY
from tests._rc2_helpers import seed_beauty_salon, seed_business_ready, seed_google_session
from tests._rc3_helpers import drive_to_questionnaire_completed

pytestmark = pytest.mark.asyncio

_PF = "review.private_feedback_submitted"
_RC = "review.review_collected"

# Distinctive strings: if any reaches an event payload the test sees it.
_FEEDBACK_TEXT = "Staff were rude, call me on 9876543210 or mail asha@example.com"
_CUSTOMER_WORDS = "Loved the haircut by Priya, ring me at 9123456780"


def _svc(db) -> CompletionService:
    return CompletionService(
        settings=get_settings(),
        session=db,
        campaign_repo=CampaignRepository(db),
        location_repo=LocationRepository(db),
        business_repo=BusinessRepository(db),
        session_repo=ReviewSessionRepository(db),
        outbox_repo=ReviewOutboxRepository(db),
        session_q_repo=SessionQuestionnaireRepository(db),
        catalog_repo=CatalogRepository(db),
        private_feedback_repo=PrivateFeedbackRepository(db),
        review_collection_repo=ReviewCollectionRepository(db),
    )


async def _events(db, campaign_id, event_name):
    stmt = (
        select(ReviewOutbox)
        .where(ReviewOutbox.payload["campaign_id"].astext == str(campaign_id))
        .where(ReviewOutbox.event_name == event_name)
        .order_by(ReviewOutbox.created_at)
    )
    return list(await db.scalars(stmt))


async def _business(db, *, owner=None):
    niche, services = await seed_beauty_salon(db)
    biz, loc, campaign = await seed_business_ready(
        db,
        niche_id=niche.id,
        enabled_service_ids=[services["haircut"].id, services["nails"].id],
        user_id=owner or uuid.uuid4(),
    )
    return biz, campaign, services


async def _submit_feedback(db, campaign, *, rating=2, text=_FEEDBACK_TEXT):
    session = await seed_google_session(db, campaign, rating=rating)
    await _svc(db).submit_private_feedback(
        campaign.public_token, session_token=session.session_token, text=text
    )
    return session


async def _submit_words(db, campaign, services, *, text=_CUSTOMER_WORDS):
    session = await drive_to_questionnaire_completed(
        db, campaign, service_ids=[services["haircut"].id]
    )
    await _svc(db).submit_words(
        campaign.public_token, session_token=session.session_token, text=text
    )
    return session


# ----------------------------------------------------------------------
# The owner is on the event
# ----------------------------------------------------------------------
async def test_private_feedback_event_names_the_business_owner(db_session):
    owner = uuid.uuid4()
    biz, campaign, _ = await _business(db_session, owner=owner)
    await _submit_feedback(db_session, campaign)

    [row] = await _events(db_session, campaign.id, _PF)
    assert row.payload["user_id"] == str(owner) == str(biz.user_id)
    assert row.payload["business_id"] == str(biz.id)
    assert row.payload["event_version"] == 2


async def test_review_collected_event_names_the_business_owner(db_session):
    owner = uuid.uuid4()
    biz, campaign, services = await _business(db_session, owner=owner)
    await _submit_words(db_session, campaign, services)

    [row] = await _events(db_session, campaign.id, _RC)
    assert row.payload["user_id"] == str(owner) == str(biz.user_id)
    assert row.payload["business_id"] == str(biz.id)
    assert row.payload["event_version"] == 2


async def test_different_businesses_resolve_to_their_own_owners(db_session):
    owner_a, owner_b = uuid.uuid4(), uuid.uuid4()
    biz_a, campaign_a, services_a = await _business(db_session, owner=owner_a)
    biz_b, campaign_b, services_b = await _business(db_session, owner=owner_b)

    await _submit_feedback(db_session, campaign_a)
    await _submit_feedback(db_session, campaign_b)
    await _submit_words(db_session, campaign_a, services_a)
    await _submit_words(db_session, campaign_b, services_b)

    for name in (_PF, _RC):
        [a] = await _events(db_session, campaign_a.id, name)
        [b] = await _events(db_session, campaign_b.id, name)
        assert (a.payload["user_id"], a.payload["business_id"]) == (str(owner_a), str(biz_a.id))
        assert (b.payload["user_id"], b.payload["business_id"]) == (str(owner_b), str(biz_b.id))


async def test_events_rebuild_through_the_registry_with_the_owner(db_session):
    """What the outbox publisher does on every attempt: the stored payload
    rebuilds into the v2 contract with the owner intact."""
    owner = uuid.uuid4()
    _, campaign, services = await _business(db_session, owner=owner)
    await _submit_feedback(db_session, campaign)
    await _submit_words(db_session, campaign, services)

    for name in (_PF, _RC):
        [row] = await _events(db_session, campaign.id, name)
        event = EVENT_REGISTRY[row.event_name].model_validate(row.payload)
        assert event.user_id == str(owner)
        assert event.event_version == 2
        assert str(event.event_id) == row.payload["event_id"]


# ----------------------------------------------------------------------
# Duplicates and privacy
# ----------------------------------------------------------------------
async def test_duplicate_submissions_emit_one_event_each(db_session):
    owner = uuid.uuid4()
    _, campaign, services = await _business(db_session, owner=owner)
    pf_session = await _submit_feedback(db_session, campaign)
    await _svc(db_session).submit_private_feedback(
        campaign.public_token, session_token=pf_session.session_token, text=_FEEDBACK_TEXT
    )
    rc_session = await _submit_words(db_session, campaign, services)
    await _svc(db_session).submit_words(
        campaign.public_token, session_token=rc_session.session_token, text=_CUSTOMER_WORDS
    )

    assert len(await _events(db_session, campaign.id, _PF)) == 1
    assert len(await _events(db_session, campaign.id, _RC)) == 1


async def test_events_carry_no_feedback_text_or_customer_contact(db_session):
    _, campaign, services = await _business(db_session)
    await _submit_feedback(db_session, campaign)
    await _submit_words(db_session, campaign, services)

    for name in (_PF, _RC):
        [row] = await _events(db_session, campaign.id, name)
        dumped = json.dumps(row.payload)
        for fragment in ("rude", "9876543210", "asha@example.com", "Priya", "9123456780"):
            assert fragment not in dumped
