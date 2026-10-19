"""GMB-10G approval integration: a generated occurrence draft cannot publish
until approved, approval creates the 10F schedule (via the API-level approval
hook AND the standalone service call), the hook is idempotent, the worker's
backstop recovers a hook that never ran, a schedule-creation failure never
corrupts the approval, and the unapproved-due / three-strikes breaker."""

from __future__ import annotations

import asyncio
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import select, update

import app.api.deps as deps
from app.api.v1.posts import post_approve_rate_limit
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.gmb_location import GmbLocation
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_schedule import GmbPostSchedule
from app.models.gmb_post_series import GmbPostSeries, GmbPostSeriesOccurrence
from app.repositories.gmb_post_series_repository import GmbPostSeriesRepository
from app.services.gmb_post_publishing_service import GmbPostPublishingService
from sendlo_shared.redis import RedisClient
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.image_test_utils import make_store
from tests.series_test_utils import (
    DistinctTextGenerator,
    cleanup as cleanup_locations,
    graph,
    insert_occurrence,
    insert_series,
    seed_location,
    series_settings,
)
from tests.test_gmb_post_publish_api import _auth_header

pytestmark = pytest.mark.asyncio

TODAY = date.today()


async def _reload(session, model, row_id):
    stmt = select(model).where(model.id == row_id).execution_options(populate_existing=True)
    return await session.scalar(stmt)


async def _generated_draft(db, *, store=None):
    store = store or make_store(series_settings())[0]
    loc = await seed_location(db)
    series = await insert_series(db, loc, start_date=TODAY + timedelta(days=1))
    occ = await insert_occurrence(db, series, TODAY + timedelta(days=1))
    svc = await graph(db, generator=DistinctTextGenerator(), store=store)
    await db.commit()
    await svc.run_generation(occ.id)
    fresh = await _reload(db, GmbPostSeriesOccurrence, occ.id)
    return loc, series, fresh, svc


def _pub(db, svc):
    return GmbPostPublishingService(
        db=db, settings=series_settings(), redis_client=svc._schedule_service._redis, location_repo=svc._locations,
        context_repo=svc._contexts, account_repo=svc._accounts, attempt_repo=svc._attempts,
        oauth_service=None, google_client=None, schedule_repo=svc._schedule_repo,
    )


# --------------------------------------------------------------------------- gating
async def test_generated_occurrence_draft_has_no_schedule_and_cannot_be_scheduled_unapproved(db_session):
    loc, series, occ, svc = await _generated_draft(db_session)
    assert occ.schedule_id is None
    outcome = await svc.schedule_occurrence(occ.id)
    assert outcome == "not_approved"
    fresh = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    assert fresh.schedule_id is None and fresh.status == "AWAITING_APPROVAL"


async def test_approving_the_draft_creates_the_10f_schedule(db_session):
    loc, series, occ, svc = await _generated_draft(db_session)
    await _pub(db_session, svc).approve(user_id=loc.owner_id, post_id=occ.post_id)
    outcome = await svc.schedule_occurrence(occ.id)
    assert outcome == "scheduled"
    fresh = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    assert fresh.status == "SCHEDULED" and fresh.schedule_id is not None
    sched = await db_session.get(GmbPostSchedule, fresh.schedule_id)
    assert sched.status == "SCHEDULED" and sched.scheduled_for == occ.scheduled_for


# --------------------------------------------------------------------------- hook
async def test_approval_hook_is_idempotent(db_session):
    loc, series, occ, svc = await _generated_draft(db_session)
    await _pub(db_session, svc).approve(user_id=loc.owner_id, post_id=occ.post_id)
    r1 = await svc.on_post_approved(occ.post_id)
    r2 = await svc.on_post_approved(occ.post_id)
    assert r1 == "scheduled" and r2 == "noop"
    count = len(list(await db_session.scalars(select(GmbPostSchedule).where(GmbPostSchedule.post_id == occ.post_id))))
    assert count == 1


async def test_hook_never_raises_and_never_corrupts_approval(db_session):
    """Even if scheduling would fail (e.g. the location becomes disabled between
    approval and the hook running), the APPROVE itself must remain successful —
    the hook only ever returns a status string, never propagates."""
    loc, series, occ, svc = await _generated_draft(db_session)
    await db_session.execute(update(GmbLocation).where(GmbLocation.id == loc.location_id).values(enabled=False))
    await db_session.commit()
    approved = await _pub(db_session, svc).approve(user_id=loc.owner_id, post_id=occ.post_id)
    assert approved.workflow_status == "APPROVED"  # unaffected
    outcome = await svc.on_post_approved(occ.post_id)
    assert outcome in ("paused", "hook_failed")
    fresh = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    assert fresh.schedule_id is None  # visibly not scheduled — not silently dropped


# ------------------------------------------------------------------------ backstop
async def test_worker_backstop_creates_the_schedule_when_the_hook_never_ran(db_session):
    loc, series, occ, svc = await _generated_draft(db_session)
    await _pub(db_session, svc).approve(user_id=loc.owner_id, post_id=occ.post_id)  # the hook is deliberately NOT called
    fresh = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    assert fresh.schedule_id is None

    processed = await svc.schedule_approved(limit=10)

    assert processed == 1
    after = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    assert after.status == "SCHEDULED" and after.schedule_id is not None


async def test_backstop_is_idempotent_alongside_the_hook(db_session):
    loc, series, occ, svc = await _generated_draft(db_session)
    await _pub(db_session, svc).approve(user_id=loc.owner_id, post_id=occ.post_id)
    await svc.on_post_approved(occ.post_id)
    processed = await svc.schedule_approved(limit=10)  # nothing left to do
    assert processed == 0
    count = len(list(await db_session.scalars(select(GmbPostSchedule).where(GmbPostSchedule.post_id == occ.post_id))))
    assert count == 1


async def test_backstop_skips_one_bad_occurrence_and_continues(db_session):
    loc, series, occ, svc = await _generated_draft(db_session)
    await _pub(db_session, svc).approve(user_id=loc.owner_id, post_id=occ.post_id)
    loc2, series2, occ2, svc2 = await _generated_draft(db_session)
    await _pub(db_session, svc2).approve(user_id=loc2.owner_id, post_id=occ2.post_id)
    # make occ2's location ineligible so its schedule attempt fails without raising
    await db_session.execute(update(GmbLocation).where(GmbLocation.id == loc2.location_id).values(enabled=False))
    await db_session.commit()

    processed = await svc.schedule_approved(limit=10)

    fresh1 = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    assert fresh1.status == "SCHEDULED"  # the good one still got scheduled


# ---------------------------------------------------------------------- via HTTP
@pytest.fixture(autouse=True)
def _http_env(monkeypatch):
    monkeypatch.setattr(deps, "google_client", FakeGoogleBusinessProfileClient())
    monkeypatch.setattr(deps, "redis_client", RedisClient(get_settings().redis_url))
    # `post_approve_rate_limit` was built at import time directly against the
    # process-wide `redis_client` singleton (not looked up via `deps.redis_client`
    # per call), so monkeypatching `deps.redis_client` above never reaches it —
    # and that singleton may already be closed by an earlier test file's own
    # cleanup in this pytest session (same posture as `test_gmb_post_schedule_api`/
    # `test_gmb_post_publish_api`, which override every post rate limit for the
    # same reason). Override it here rather than exercise the real limiter.
    app.dependency_overrides[post_approve_rate_limit] = lambda: None
    yield
    app.dependency_overrides.pop(post_approve_rate_limit, None)


def _seed_committed_draft() -> dict:
    """`TestClient` opens its own REAL database connection via `get_db()` on its
    OWN event loop (distinct from pytest-asyncio's per-test loop) — reusing a
    connection opened on the async test's loop breaks under it (the same reason
    `test_gmb_post_publish_api._seed_enabled_location` seeds via a fresh,
    synchronous `asyncio.run()` rather than the test's own loop). So this seed
    step runs in its own isolated loop too, entirely before `TestClient` opens."""

    async def _impl() -> dict:
        store, _fake = make_store(series_settings())
        async with database.session_scope() as session:
            loc, series, occ, _svc = await _generated_draft(session, store=store)
        await database.dispose()
        return {"loc": loc, "series_id": str(series.id), "occ_id": occ.id, "occ_date": str(occ.occurrence_date), "post_id": occ.post_id}

    return asyncio.run(_impl())


def test_approve_endpoint_triggers_the_schedule_hook():
    """The route-level integration: `POST /gmb/posts/{id}/approve` calls
    `series.on_post_approved` right after committing the approval."""
    seeded = _seed_committed_draft()
    loc = seeded["loc"]

    with TestClient(app) as client:
        resp = client.post(f"/api/v1/gmb/posts/{seeded['post_id']}/approve", headers=_auth_header(loc.owner_id))
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["workflow_status"] == "APPROVED"
    ref = data["series"]
    # The slot's identity (unchanged contract)…
    assert {k: ref[k] for k in ("series_id", "occurrence_id", "occurrence_date")} == {
        "series_id": seeded["series_id"], "occurrence_id": str(seeded["occ_id"]), "occurrence_date": seeded["occ_date"],
    }
    # …plus (GMB-C2-3, additive) its state after the approval hook scheduled it, and its time.
    assert ref["status"] == "SCHEDULED" and ref["series_status"] == "ACTIVE"
    assert ref["scheduled_local"] and ref["scheduled_for"] and ref["time_zone"]

    async def _check_and_cleanup():
        async with database.session_scope() as session:
            fresh = await _reload(session, GmbPostSeriesOccurrence, seeded["occ_id"])
            assert fresh.status == "SCHEDULED" and fresh.schedule_id is not None
            await cleanup_locations(session, loc)
        await database.dispose()

    asyncio.run(_check_and_cleanup())


# -------------------------------------------------------------- unapproved / breaker
async def test_unapproved_at_due_time_expires_and_series_continues(db_session):
    loc, series, occ, svc = await _generated_draft(db_session)
    await db_session.execute(update(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.id == occ.id).values(scheduled_for=datetime.now(timezone.utc) - timedelta(minutes=1)))
    expired = await svc.expire()
    assert expired == 1
    fresh = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    assert fresh.status == "EXPIRED" and fresh.failure_reason == "NOT_APPROVED"
    series_fresh = await _reload(db_session, GmbPostSeries, series.id)
    assert series_fresh.status == "ACTIVE" and series_fresh.consecutive_unapproved == 1


async def test_three_consecutive_unapproved_pauses_the_series(db_session):
    loc = await seed_location(db_session)
    series = await insert_series(db_session, loc, start_date=TODAY + timedelta(days=1))
    svc = await graph(db_session, generator=DistinctTextGenerator())
    for i in range(3):
        occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=1 + i), status="AWAITING_APPROVAL")
        await db_session.execute(update(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.id == occ.id).values(scheduled_for=datetime.now(timezone.utc) - timedelta(minutes=1)))
    await svc.expire()
    fresh = await _reload(db_session, GmbPostSeries, series.id)
    assert fresh.status == "PAUSED" and fresh.paused_reason == "NO_APPROVALS"


async def test_a_published_occurrence_resets_the_unapproved_counter(db_session):
    loc = await seed_location(db_session)
    series = await insert_series(db_session, loc, start_date=TODAY + timedelta(days=1), consecutive_unapproved=2)
    svc = await graph(db_session, generator=DistinctTextGenerator())
    await svc._record_outcome(series.id, success=True)
    fresh = await _reload(db_session, GmbPostSeries, series.id)
    assert fresh.consecutive_unapproved == 0 and fresh.consecutive_failures == 0
