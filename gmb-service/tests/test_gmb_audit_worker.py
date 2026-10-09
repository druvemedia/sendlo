"""GMB-AUDIT-1 worker/runner against real Postgres: the full pipeline, PARTIAL
vs FAILED, duplicate-execution protection, stale-claim recovery, AI fallback
inside the pipeline, and the retention sweeps. Google is faked; AI runs in
template mode unless a test injects an analyzer."""

from __future__ import annotations

import asyncio
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

from app.core.config import get_settings
from app.db.session import database
from app.models.gmb_account import GmbAccount
from app.models.gmb_audit import GmbAudit
from app.models.gmb_location import GmbLocation
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_audit_repository import ActiveAuditExists, GmbAuditRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.services.audit.ai import AuditAnalyzer
from app.services.audit.catalog import CATALOG, CATALOG_VERSION, ENGINE_VERSION
from app.services.google_client import GoogleAuthExpiredError, GooglePermissionDeniedError
from app.workers import gmb_audit_worker
from tests.audit_test_utils import raw_attributes, raw_categories, raw_daily_metrics, raw_media, raw_posts, raw_profile, raw_reviews
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio
SETTINGS = get_settings().model_copy(update={"gmb_audit_ai_provider": "template"})


@pytest_asyncio.fixture(autouse=True)
async def _dispose():
    yield
    await database.dispose()


def _google(resource: str) -> FakeGoogleBusinessProfileClient:
    g = FakeGoogleBusinessProfileClient()
    g.audit_profile = raw_profile()
    g.categories_by_name = {c["name"]: c for c in raw_categories()}
    g.review_pages[resource] = [{"reviews": raw_reviews(20), "totalReviewCount": 20, "averageRating": 4.7}]
    g.audit_post_pages = [(raw_posts(6), None)]
    g.media_pages = [raw_media()]
    g.location_attributes, g.available_attributes = raw_attributes()
    return g


async def _seed(*, connected: bool = True) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, str]:
    resource = f"accounts/1/locations/{uuid.uuid4().hex[:8]}"
    now = datetime.now(timezone.utc)
    user_id = uuid.uuid4()
    async with database.session_scope() as session:
        accounts = GmbAccountRepository(session)
        account = await accounts.upsert_by_google_user_id(
            user_id=user_id, google_user_id=f"g-{uuid.uuid4().hex[:8]}", access_token="tok", refresh_token="ref",
            token_expires_at=now + timedelta(hours=1), scope="openid email https://www.googleapis.com/auth/business.manage", email=None,
        )
        if not connected:
            await accounts.disconnect(account)
        location = await GmbLocationRepository(session).upsert(
            gmb_account_id=account.id, google_account_resource="accounts/1", google_location_resource=resource,
            display_name="Skyra", address=None, is_verified=True, synced_at=now, content_expires_at=now + timedelta(days=20),
        )
        return user_id, account.id, location.id, resource


async def _queue(user_id, location_id) -> uuid.UUID:
    async with database.session_scope() as session:
        row = await GmbAuditRepository(session).insert(
            user_id=user_id, location_id=location_id, engine_version=ENGINE_VERSION, catalog_version=CATALOG_VERSION
        )
        return row.id


async def _load(audit_id) -> GmbAudit | None:
    async with database.session_scope() as session:
        return await GmbAuditRepository(session).get(audit_id)


async def _cleanup(account_id, location_id):
    async with database.session_scope() as session:
        await session.execute(delete(GmbAudit).where(GmbAudit.gmb_location_id == location_id))
        await session.execute(delete(GmbLocation).where(GmbLocation.id == location_id))
        await session.execute(delete(GmbAccount).where(GmbAccount.id == account_id))


async def _run(audit_id, google, settings=SETTINGS, analyzer=None) -> str:
    return await gmb_audit_worker._run_one(audit_id, settings=settings, google=google, analyzer=analyzer)


@pytest_asyncio.fixture
async def seeded():
    user_id, account_id, location_id, resource = await _seed()
    yield user_id, account_id, location_id, resource
    await _cleanup(account_id, location_id)


# --------------------------------------------------------------- pipeline
async def test_full_audit_without_performance_is_partial_with_complete_result(seeded):
    user_id, _, location_id, resource = seeded
    audit_id = await _queue(user_id, location_id)
    assert await _run(audit_id, _google(resource)) == "partial"
    a = await _load(audit_id)
    assert a.status == "PARTIAL" and a.completed_at and a.attempt_count == 1 and a.claim_token is None
    assert len(a.findings) == len(CATALOG)
    assert a.overall_score is not None and a.risk_gate == "NONE"
    assert a.domain_scores["PERFORMANCE"]["status"] == "INSUFFICIENT_DATA"
    assert a.source_status["PERFORMANCE"]["state"] == "UNAVAILABLE"
    assert a.ai_status == "TEMPLATE" and a.ai_fallback_reason == "ai_template"
    assert a.ai_analysis["executive_summary"]
    # retention boundary: Google values only in the evidence tier
    first = a.findings[0]
    assert "detail" not in first and "values" not in first
    assert a.evidence["findings"][first["finding_id"]]["detail"]
    assert a.evidence["business"]["name"] == "Skyra Beauty Parlour"
    assert a.evidence_expires_at - a.completed_at <= timedelta(days=30, minutes=1)
    assert a.result_expires_at > a.completed_at


async def test_full_audit_with_performance_completes(seeded):
    user_id, _, location_id, resource = seeded
    g = _google(resource)
    today = datetime.now(timezone.utc).date()
    g.daily_metrics = raw_daily_metrics(start=today - timedelta(days=402), end=today - timedelta(days=3))
    g.keyword_pages = [{"searchKeywordsCounts": [{"searchKeyword": "hair salon vashi", "insightsValue": {"value": "40"}}]}]
    audit_id = await _queue(user_id, location_id)
    settings = SETTINGS.model_copy(update={"gmb_audit_performance_enabled": True})
    assert await _run(audit_id, g, settings=settings) == "completed"
    a = await _load(audit_id)
    assert a.status == "COMPLETED" and a.domain_scores["PERFORMANCE"]["status"] == "SCORED"


async def test_one_failed_source_gives_partial_with_that_domain_insufficient(seeded):
    user_id, _, location_id, resource = seeded
    g = _google(resource)
    g.media_pages = [GooglePermissionDeniedError("403")]
    audit_id = await _queue(user_id, location_id)
    assert await _run(audit_id, g) == "partial"
    a = await _load(audit_id)
    assert a.source_status["MEDIA"]["state"] == "FAILED"
    assert a.domain_scores["PHOTOS"]["status"] == "INSUFFICIENT_DATA"
    assert a.domain_scores["REPUTATION"]["status"] == "SCORED"


async def test_no_google_data_at_all_fails(seeded):
    user_id, _, location_id, resource = seeded
    g = FakeGoogleBusinessProfileClient()
    denied = GooglePermissionDeniedError("403")
    g.audit_profile = denied
    g.google_updated = denied
    g.location_attributes = denied
    g.review_pages[resource] = [denied]
    g.audit_post_pages = [denied]
    g.media_pages = [denied]
    audit_id = await _queue(user_id, location_id)
    assert await _run(audit_id, g) == "failed"
    a = await _load(audit_id)
    assert a.status == "FAILED" and a.failure_reason == "no_google_data" and a.findings is None
    assert a.result_expires_at is not None


async def test_auth_failure_everywhere_fails_the_audit(seeded):
    user_id, _, location_id, resource = seeded
    g = FakeGoogleBusinessProfileClient()
    g.refresh_should_fail = True
    expired = GoogleAuthExpiredError("401")
    for attr in ("audit_profile", "google_updated", "location_attributes"):
        setattr(g, attr, expired)
    g.review_pages[resource] = [expired]
    g.audit_post_pages = [expired]
    g.media_pages = [expired]
    audit_id = await _queue(user_id, location_id)
    assert await _run(audit_id, g) == "failed"
    assert (await _load(audit_id)).failure_reason == "no_google_data"


async def test_account_disconnected_after_queueing_fails():
    user_id, account_id, location_id, resource = await _seed()
    try:
        audit_id = await _queue(user_id, location_id)
        async with database.session_scope() as session:
            await session.execute(update(GmbAccount).where(GmbAccount.id == account_id).values(connected=False))
        assert await _run(audit_id, _google(resource)) == "failed"
        assert (await _load(audit_id)).failure_reason == "account_disconnected"
    finally:
        await _cleanup(account_id, location_id)


async def test_ai_router_failure_inside_pipeline_still_completes(seeded):
    user_id, _, location_id, resource = seeded
    settings = SETTINGS.model_copy(update={"gmb_audit_ai_provider": "remote"})

    async def broken_router():
        raise RuntimeError("provider config unavailable")

    analyzer = AuditAnalyzer(settings=settings, router_factory=broken_router)
    audit_id = await _queue(user_id, location_id)
    assert await _run(audit_id, _google(resource), settings=settings, analyzer=analyzer) == "partial"
    a = await _load(audit_id)
    assert a.ai_status == "TEMPLATE" and a.ai_fallback_reason == "provider_config_unavailable"


# ----------------------------------------------- duplicates / idempotency
async def test_only_one_running_audit_per_location(seeded):
    user_id, _, location_id, _ = seeded
    await _queue(user_id, location_id)
    with pytest.raises(ActiveAuditExists):
        await _queue(user_id, location_id)


async def test_a_completed_audit_frees_the_slot(seeded):
    user_id, _, location_id, resource = seeded
    first = await _queue(user_id, location_id)
    await _run(first, _google(resource))
    second = await _queue(user_id, location_id)
    assert second != first


async def test_concurrent_runs_of_the_same_audit_claim_exactly_once(seeded):
    user_id, _, location_id, resource = seeded
    audit_id = await _queue(user_id, location_id)
    g = _google(resource)
    g.review_pages[resource] = [{"reviews": raw_reviews(5), "totalReviewCount": 5, "averageRating": 4.5}] * 2
    results = await asyncio.gather(_run(audit_id, g), _run(audit_id, g))
    assert sorted(results) == ["claim_lost", "partial"]
    assert (await _load(audit_id)).attempt_count == 1


async def test_rerunning_a_finished_audit_does_nothing(seeded):
    user_id, _, location_id, resource = seeded
    audit_id = await _queue(user_id, location_id)
    await _run(audit_id, _google(resource))
    before = await _load(audit_id)
    assert await _run(audit_id, _google(resource)) == "claim_lost"
    after = await _load(audit_id)
    assert after.completed_at == before.completed_at and after.findings == before.findings


# ------------------------------------------------------------ stale claims
async def _make_stale(audit_id, *, attempts: int):
    async with database.session_scope() as session:
        await session.execute(update(GmbAudit).where(GmbAudit.id == audit_id).values(
            status="COLLECTING", claim_token=uuid.uuid4(), claimed_at=datetime.now(timezone.utc) - timedelta(hours=2),
            attempt_count=attempts))


async def test_abandoned_run_is_requeued_and_completed(seeded, monkeypatch):
    user_id, _, location_id, resource = seeded
    audit_id = await _queue(user_id, location_id)
    await _make_stale(audit_id, attempts=1)
    monkeypatch.setattr(gmb_audit_worker, "google_client", _google(resource))
    await gmb_audit_worker.run_once(settings=SETTINGS)
    a = await _load(audit_id)
    assert a.status == "PARTIAL" and a.attempt_count == 2


async def test_abandoned_run_out_of_attempts_fails(seeded):
    user_id, _, location_id, _ = seeded
    audit_id = await _queue(user_id, location_id)
    await _make_stale(audit_id, attempts=SETTINGS.gmb_audit_max_attempts)
    await gmb_audit_worker.run_once(settings=SETTINGS)
    a = await _load(audit_id)
    assert a.status == "FAILED" and a.failure_reason == "max_attempts_exceeded"


async def test_fresh_claims_are_not_taken_over(seeded):
    user_id, _, location_id, _ = seeded
    audit_id = await _queue(user_id, location_id)
    async with database.session_scope() as session:
        await session.execute(update(GmbAudit).where(GmbAudit.id == audit_id).values(
            status="COLLECTING", claim_token=uuid.uuid4(), claimed_at=datetime.now(timezone.utc), attempt_count=1))
    await gmb_audit_worker.run_once(settings=SETTINGS)
    assert (await _load(audit_id)).status == "COLLECTING"


# --------------------------------------------------------------- retention
async def test_retention_clears_evidence_then_deletes_results(seeded):
    user_id, _, location_id, resource = seeded
    audit_id = await _queue(user_id, location_id)
    await _run(audit_id, _google(resource))
    async with database.session_scope() as session:
        await session.execute(update(GmbAudit).where(GmbAudit.id == audit_id).values(
            evidence_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    cleared, _ = await gmb_audit_worker.run_retention(settings=SETTINGS)
    assert cleared >= 1
    a = await _load(audit_id)
    assert a.evidence is None and a.ai_analysis is None and a.evidence_cleared_at is not None
    assert a.findings and a.overall_score is not None  # result tier kept
    await gmb_audit_worker.run_retention(settings=SETTINGS)  # idempotent: a cleared row is never re-cleared
    assert (await _load(audit_id)).evidence_cleared_at == a.evidence_cleared_at
    async with database.session_scope() as session:
        await session.execute(update(GmbAudit).where(GmbAudit.id == audit_id).values(
            result_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    _, deleted = await gmb_audit_worker.run_retention(settings=SETTINGS)
    assert deleted >= 1 and await _load(audit_id) is None


async def test_location_delete_cascades_at_database_level():
    user_id, account_id, location_id, _ = await _seed()
    audit_id = await _queue(user_id, location_id)
    async with database.session_scope() as session:
        await session.execute(delete(GmbLocation).where(GmbLocation.id == location_id))
        await session.execute(delete(GmbAccount).where(GmbAccount.id == account_id))
    async with database.session_scope() as session:
        assert (await session.scalar(select(GmbAudit).where(GmbAudit.id == audit_id))) is None
