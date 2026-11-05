"""Sendlo V1.1 — review-service account-deletion steps under product
decision D6 (2026-11-06): the account loses access; historical review,
customer and business data is RETAINED, never deleted or reassigned.

Real Postgres (`db_session`, rolled back) with a full real customer funnel
driven by the repo's own helpers; API-level tests use the real app and
real JWTs."""

import asyncio
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.config import get_settings
from app.db.session import database
from app.models.business import Business
from app.models.business_context import BusinessContextVersion
from app.models.campaign import Campaign
from app.models.enums import ContextSource
from app.models.generated_review import GeneratedReview
from app.models.location import Location
from app.models.private_feedback import PrivateFeedback
from app.models.questionnaire_generation_attempt import QuestionnaireGenerationAttempt
from app.models.review_collection import ReviewCollection
from app.models.review_handoff import ReviewHandoff
from app.models.review_session import ReviewSession
from app.services.admin_purge_service import AdminPurgeService
from sendlo_shared.exceptions import ConflictException
from sendlo_shared.security import create_access_token
from tests._rc6_helpers import drive_full, seed

_CUSTOMER_MODELS = (ReviewSession, ReviewCollection, GeneratedReview, ReviewHandoff)


async def _snapshot(db, biz, campaign) -> dict:
    counts = {}
    for model in _CUSTOMER_MODELS:
        counts[model.__tablename__] = await db.scalar(
            select(func.count()).select_from(model).where(model.campaign_id == campaign.id)
        )
    for model in (BusinessContextVersion, QuestionnaireGenerationAttempt, PrivateFeedback):
        counts[model.__tablename__] = await db.scalar(
            select(func.count()).select_from(model).where(model.business_id == biz.id)
        )
    return counts


async def _funnel(db, user_id=None):
    biz, loc, campaign, services, user_id = await seed(db, user_id=user_id)
    await drive_full(db, campaign, service_ids=[services["haircut"].id])  # full real customer journey
    db.add(BusinessContextVersion(business_id=biz.id, source=ContextSource.BUSINESS_OWNER, version=1))
    biz.logo_url = "http://localhost/business-images/logo"
    await db.flush()
    return biz, loc, campaign, user_id


@pytest.mark.asyncio
async def test_stop_collection_retains_everything_and_deletes_nothing(db_session):
    biz, loc, campaign, user_id = await _funnel(db_session)
    before = await _snapshot(db_session, biz, campaign)
    assert before["review_sessions"] >= 1 and before["business_context_versions"] == 1

    result = await AdminPurgeService(session=db_session).stop_collection(user_id)

    assert result["collection_stopped"] is True and result["deleted"] == {}
    assert result["retained"]["counts"]["business_context_versions"] == 1
    assert result["retained"]["counts"]["business_images"] == 1
    for model, row_id in ((Business, biz.id), (Location, loc.id), (Campaign, campaign.id)):
        row = await db_session.get(model, row_id, populate_existing=True)
        assert row is not None and row.is_active is False
    refreshed = await db_session.get(Business, biz.id, populate_existing=True)
    assert refreshed.user_id == user_id  # never reassigned
    assert refreshed.logo_url is not None  # retained historical file reference
    assert await _snapshot(db_session, biz, campaign) == before  # nothing deleted, anywhere

    again = await AdminPurgeService(session=db_session).stop_collection(user_id)  # idempotent
    assert again["deactivated_now"] == {"businesses": 0, "locations": 0, "campaigns": 0}
    assert await _snapshot(db_session, biz, campaign) == before


@pytest.mark.asyncio
async def test_retention_record_requires_stopped_collection_and_counts_retained_data(db_session):
    biz, _, campaign, user_id = await _funnel(db_session)
    service = AdminPurgeService(session=db_session)
    with pytest.raises(ConflictException):
        await service.record_retention(user_id)  # collection still live → never recorded

    await service.stop_collection(user_id)
    before = await _snapshot(db_session, biz, campaign)
    record = await service.record_retention(user_id)

    counts = record["retained"]["counts"]
    assert counts["review_sessions"] == before["review_sessions"] and counts["businesses"] == 1
    assert record["deleted"] == {} and record["access"]["collection_active"] is False
    assert "D6" in record["decision"] and "D1" in record["retention_period"]
    assert await _snapshot(db_session, biz, campaign) == before


@pytest.mark.asyncio
async def test_another_owner_is_untouched(db_session):
    _, _, _, deleted_user = await _funnel(db_session)
    other_biz, other_loc, other_campaign, _ = await _funnel(db_session)
    await AdminPurgeService(session=db_session).stop_collection(deleted_user)
    for model, row_id in ((Business, other_biz.id), (Location, other_loc.id), (Campaign, other_campaign.id)):
        assert (await db_session.get(model, row_id, populate_existing=True)).is_active is True


@pytest.mark.asyncio
async def test_user_without_businesses_is_a_successful_no_op(db_session):
    service = AdminPurgeService(session=db_session)
    assert (await service.stop_collection(uuid.uuid4()))["businesses_found"] == 0
    assert (await service.record_retention(uuid.uuid4()))["businesses_found"] == 0


def _owner(user_id: uuid.UUID) -> dict[str, str]:
    s = get_settings()
    token = create_access_token(
        subject=str(user_id), secret_key=s.jwt_secret_key, algorithm=s.jwt_algorithm,
        session_id=str(uuid.uuid4()), issuer=s.jwt_issuer, audience=s.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


def _admin() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {get_settings().admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": "account-deletion-worker",
    }


def _cleanup(business_id: str) -> None:
    async def _impl():
        await database.dispose()  # drop connections bound to the TestClient's loop
        async with database.session_scope() as session:
            biz = await session.get(Business, uuid.UUID(business_id))
            if biz is not None:
                await session.delete(biz)
        await database.dispose()

    asyncio.run(_impl())


def test_a_new_identity_never_sees_the_retained_records_and_routes_need_the_credential():
    """Re-registration with the same email/phone always yields a NEW auth
    UUID (review-service has no email/phone/Google key at all), so the only
    question is whether a different identity can reach the old rows."""
    old_user, new_user = uuid.uuid4(), uuid.uuid4()
    with TestClient(app_()) as client:
        created = client.post("/api/v1/review/businesses", json={"name": "Retained Salon"}, headers=_owner(old_user))
        assert created.status_code == 200, created.text
        business_id = created.json()["data"]["id"]
        try:
            assert client.post(f"/api/v1/internal/users/{old_user}/review-collection/stop").status_code == 401
            assert client.post(f"/api/v1/internal/users/{old_user}/review-data/retention").status_code == 401
            stop = client.post(f"/api/v1/internal/users/{old_user}/review-collection/stop", headers=_admin())
            record = client.post(f"/api/v1/internal/users/{old_user}/review-data/retention", headers=_admin())
            assert stop.status_code == 200 and record.status_code == 200, record.text
            assert record.json()["data"]["retained"]["counts"]["businesses"] == 1

            assert client.get("/api/v1/review/businesses", headers=_owner(new_user)).json()["data"] == []
            assert client.get(f"/api/v1/review/businesses/{business_id}", headers=_owner(new_user)).status_code == 404
            # The record itself is still on the server, unchanged in ownership.
            listed = client.get("/api/v1/review/businesses", headers=_owner(old_user)).json()["data"]
            assert [b["id"] for b in listed] == [business_id]
        finally:
            _cleanup(business_id)


def app_():
    from app.main import app

    return app
