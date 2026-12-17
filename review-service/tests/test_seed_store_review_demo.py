"""The store review account's sample data: what it creates, that it is
owned by that account only, that it invents no Google link or customer
activity, and that it is safe to run twice."""

import uuid

import pytest
from sqlalchemy import text

from app.repositories.catalog_repository import CatalogRepository
from app.scripts import seed_store_review_demo as demo
from app.scripts.seed_questionnaire import BEAUTY_SALON
from app.services.catalog_service import CatalogService

pytestmark = pytest.mark.asyncio


async def _count(session, sql: str, **params) -> int:
    return (await session.execute(text(sql), params)).scalar()


async def test_dry_run_changes_nothing(db_session):
    user_id = uuid.uuid4()
    outcome = await demo.seed(db_session, user_id=user_id, apply=False)
    assert outcome.action == "would_create"
    assert await _count(db_session, "SELECT count(*) FROM review.businesses WHERE user_id = :u", u=user_id) == 0


async def test_creates_a_labelled_business_with_campaigns_and_no_invented_activity(db_session):
    await CatalogService(catalog_repo=CatalogRepository(db_session)).upsert_catalog(
        niche=BEAUTY_SALON["niche"], services=BEAUTY_SALON["services"]
    )
    user_id = uuid.uuid4()

    outcome = await demo.seed(db_session, user_id=user_id, apply=True)

    assert outcome.action == "created"
    business = (await db_session.execute(
        text("SELECT id, name, description, niche_id FROM review.businesses WHERE user_id = :u"), {"u": user_id}
    )).one()
    assert "(Sample)" in business.name and "not a real" in business.description
    assert business.niche_id is not None
    campaigns = (await db_session.execute(
        text(
            "SELECT c.is_active, c.google_review_url, l.google_review_url AS location_url FROM review.campaigns c "
            "JOIN review.locations l ON l.id = c.location_id WHERE l.business_id = :b"
        ),
        {"b": business.id},
    )).all()
    assert len(campaigns) == 2 and all(c.is_active for c in campaigns)
    assert all(c.google_review_url is None and c.location_url is None for c in campaigns)
    assert await _count(
        db_session, "SELECT count(*) FROM review.business_services WHERE business_id = :b AND is_enabled", b=business.id
    ) == len(BEAUTY_SALON["services"])
    assert await _count(db_session, "SELECT count(*) FROM review.business_context_versions WHERE business_id = :b", b=business.id) == 1
    # No customer activity is invented.
    for table in ("review_sessions", "generated_reviews", "private_feedback"):
        assert await _count(
            db_session,
            f"SELECT count(*) FROM review.{table} t JOIN review.campaigns c ON c.id = t.campaign_id "
            "JOIN review.locations l ON l.id = c.location_id WHERE l.business_id = :b",
            b=business.id,
        ) == 0


async def test_running_it_again_changes_nothing(db_session):
    user_id = uuid.uuid4()
    assert (await demo.seed(db_session, user_id=user_id, apply=True)).action == "created"
    assert (await demo.seed(db_session, user_id=user_id, apply=True)).action == "exists"
    assert await _count(db_session, "SELECT count(*) FROM review.businesses WHERE user_id = :u", u=user_id) == 1


async def test_another_accounts_business_of_the_same_name_does_not_count(db_session):
    first, second = uuid.uuid4(), uuid.uuid4()
    await demo.seed(db_session, user_id=first, apply=True)
    assert (await demo.seed(db_session, user_id=second, apply=True)).action == "created"
