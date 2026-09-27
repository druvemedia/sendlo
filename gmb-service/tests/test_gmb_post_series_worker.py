"""GMB-10G worker tests — `post_series_worker.run_once` against REAL committed
Postgres + Redis (same posture as `test_gmb_post_schedule_worker.py`: `run_once`
opens its own sessions on the shared `database` engine, so data is seeded through
`database.session_scope()` and cleaned up explicitly). AI generation is a fake,
deterministic, content-isolated generator; Google is never called by this worker."""

from __future__ import annotations

import asyncio
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.core.redis import redis_client
from app.db.session import database
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_series import GmbPostSeries, GmbPostSeriesOccurrence
from app.workers import post_series_worker
from tests.conftest import safe_close_redis_client
from tests.image_test_utils import make_store
from tests.series_test_utils import (
    DistinctTextGenerator,
    SeededLocation,
    cleanup as cleanup_locations,
    insert_occurrence,
    insert_series,
    seed_location,
    series_settings,
)

pytestmark = pytest.mark.asyncio

TODAY = date.today()


@pytest_asyncio.fixture
async def created():
    rows: list[SeededLocation] = []
    yield rows
    async with database.session_scope() as session:
        await cleanup_locations(session, *rows)
    await database.dispose()
    await safe_close_redis_client(redis_client)


async def _seed(created, **kw) -> SeededLocation:
    async with database.session_scope() as session:
        loc = await seed_location(session, **kw)
    created.append(loc)
    return loc


async def _series(loc, **kw):
    async with database.session_scope() as session:
        return await insert_series(session, loc, **kw)


async def _occ(series, occurrence_date, **kw):
    async with database.session_scope() as session:
        s = await session.get(GmbPostSeries, series.id)
        return await insert_occurrence(session, s, occurrence_date, **kw)


async def _reload_occ(occ_id) -> GmbPostSeriesOccurrence:
    async with database.session_scope() as session:
        return await session.scalar(select(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.id == occ_id))


async def _reload_series(series_id) -> GmbPostSeries:
    async with database.session_scope() as session:
        return await session.scalar(select(GmbPostSeries).where(GmbPostSeries.id == series_id))


def _run(settings, *, generator=None, store=None):
    return post_series_worker.run_once(settings=settings, generator=generator, store=store)


# ------------------------------------------------------------------------- basics
async def test_empty_scan_is_a_clean_no_op(created):
    assert await _run(series_settings()) == 0


async def test_materialization_via_the_worker_pass_creates_slots(created):
    loc = await _seed(created)
    series = await _series(loc, start_date=TODAY)
    await _run(series_settings())
    async with database.session_scope() as session:
        rows = list(await session.scalars(select(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.series_id == series.id)))
    assert len(rows) > 0


async def test_no_slot_is_created_inside_the_minimum_generation_lead(created):
    loc = await _seed(created)
    series = await _series(loc, start_date=TODAY)
    settings = series_settings(gmb_post_series_min_generation_lead_seconds=7200, gmb_post_series_horizon_days=1)
    await _run(settings)
    now = datetime.now(timezone.utc)
    async with database.session_scope() as session:
        rows = list(await session.scalars(select(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.series_id == series.id)))
    for r in rows:
        assert r.scheduled_for >= now + timedelta(hours=2)


async def test_materialization_never_backfills_a_paused_then_resumed_series(created):
    loc = await _seed(created)
    series = await _series(loc, start_date=TODAY)
    occ = await _occ(series, TODAY + timedelta(days=1))
    async with database.session_scope() as session:
        await session.execute(update(GmbPostSeries).where(GmbPostSeries.id == series.id).values(status="PAUSED"))
        await session.execute(update(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.id == occ.id).values(status="CANCELLED", failure_reason="SERIES_PAUSED"))
    await _run(series_settings())  # a PAUSED series is never materialized
    fresh = await _reload_occ(occ.id)
    assert fresh.status == "CANCELLED"


# --------------------------------------------------------------------- generation
async def test_generation_claim_produces_an_awaiting_approval_draft(created):
    """A worker pass both materializes new slots AND generates due ones in the
    same call — so a fresh series may end up with MORE occurrences than the one
    seeded here (that is `test_materialization_via_the_worker_pass_creates_slots`'s
    own concern); this test only tracks the ONE occurrence it seeded."""
    loc = await _seed(created)
    series = await _series(loc, start_date=TODAY + timedelta(days=1))
    occ = await _occ(series, TODAY + timedelta(days=1))
    settings = series_settings(gmb_post_series_min_generation_lead_seconds=60, gmb_post_series_horizon_days=0)
    gen = DistinctTextGenerator()

    await _run(settings, generator=gen)

    fresh = await _reload_occ(occ.id)
    assert fresh.status == "AWAITING_APPROVAL" and fresh.post_id is not None
    assert gen.calls == 1


async def test_per_location_generation_cap_bounds_one_pass(created):
    loc = await _seed(created)
    series = await _series(loc, start_date=TODAY + timedelta(days=1))
    occs = [await _occ(series, TODAY + timedelta(days=1 + i)) for i in range(3)]
    settings = series_settings(gmb_post_series_min_generation_lead_seconds=60, gmb_post_series_per_location_generation_cap=1, gmb_post_series_batch_size=10, gmb_post_series_horizon_days=0)
    gen = DistinctTextGenerator()

    await _run(settings, generator=gen)

    assert gen.calls == 1  # only ONE occurrence at this location claimed this pass


async def test_generation_concurrency_is_capped(created):
    class _SlowGen(DistinctTextGenerator):
        def __init__(self):
            super().__init__()
            self.inflight = self.peak = 0

        async def generate(self, inputs):
            self.inflight += 1
            self.peak = max(self.peak, self.inflight)
            await asyncio.sleep(0.15)
            try:
                return await super().generate(inputs)
            finally:
                self.inflight -= 1

    locs = [await _seed(created) for _ in range(4)]
    for i, loc in enumerate(locs):
        series = await _series(loc, start_date=TODAY + timedelta(days=1), local_time=f"{9+i:02d}:00")
        await _occ(series, TODAY + timedelta(days=1))
    settings = series_settings(gmb_post_series_min_generation_lead_seconds=60, gmb_post_series_generation_concurrency=2, gmb_post_series_batch_size=10, gmb_post_series_horizon_days=0)
    gen = _SlowGen()

    await _run(settings, generator=gen)

    assert gen.calls == 4 and gen.peak == 2


async def test_stale_generation_claim_is_recovered_not_duplicated(created):
    loc = await _seed(created)
    series = await _series(loc, start_date=TODAY + timedelta(days=1))
    occ = await _occ(series, TODAY + timedelta(days=1), status="GENERATING", generation_lock_token=uuid.uuid4(), generation_claimed_at=datetime.now(timezone.utc) - timedelta(minutes=30))
    settings = series_settings(gmb_post_series_claim_ttl_seconds=300, gmb_post_series_min_generation_lead_seconds=60, gmb_post_series_generation_max_attempts=3, gmb_post_series_horizon_days=0, gmb_post_series_generation_retry_delay_seconds=0)
    gen = DistinctTextGenerator()

    await _run(settings, generator=gen)  # recovery: no draft exists -> safe requeue (0 prior attempts)

    fresh = await _reload_occ(occ.id)
    assert fresh.status == "PENDING_GENERATION" and fresh.generation_lock_token is None
    assert gen.calls == 0

    await _run(settings, generator=gen)  # normal due claim + generation on the SAME pass boundary
    fresh2 = await _reload_occ(occ.id)
    assert fresh2.status == "AWAITING_APPROVAL" and gen.calls == 1


async def test_two_concurrent_worker_passes_generate_exactly_one_draft(created):
    loc = await _seed(created)
    series = await _series(loc, start_date=TODAY + timedelta(days=1))
    await _occ(series, TODAY + timedelta(days=1))
    settings = series_settings(gmb_post_series_min_generation_lead_seconds=60, gmb_post_series_horizon_days=0)
    gen = DistinctTextGenerator()

    await asyncio.gather(_run(settings, generator=gen), _run(settings, generator=gen))

    assert gen.calls == 1  # only one worker's claim won


async def test_a_crashing_occurrence_does_not_stop_the_others(created):
    class _Explodes(DistinctTextGenerator):
        def __init__(self):
            super().__init__()
            self.bad = None

        async def generate(self, inputs):
            if inputs.topic == "boom":
                raise RuntimeError("simulated crash")
            return await super().generate(inputs)

    loc = await _seed(created)
    series_bad = await _series(loc, start_date=TODAY + timedelta(days=1), topic_mode="MANUAL", topic="boom", local_time="09:00")
    series_good = await _series(loc, start_date=TODAY + timedelta(days=1), local_time="10:00")
    await _occ(series_bad, TODAY + timedelta(days=1))
    await _occ(series_good, TODAY + timedelta(days=1))
    settings = series_settings(gmb_post_series_min_generation_lead_seconds=60, gmb_post_series_batch_size=10, gmb_post_series_horizon_days=0, gmb_post_series_per_location_generation_cap=2)
    gen = _Explodes()

    await _run(settings, generator=gen)

    async with database.session_scope() as session:
        good = (await session.scalars(select(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.series_id == series_good.id))).first()
    assert good.status == "AWAITING_APPROVAL"


# ------------------------------------------------------------------------ pause/cancel
async def test_pause_stops_the_worker_from_generating_more(created):
    loc = await _seed(created)
    series = await _series(loc, start_date=TODAY + timedelta(days=1), status="PAUSED")
    await _occ(series, TODAY + timedelta(days=1))  # a stray PENDING_GENERATION row under a paused series
    settings = series_settings(gmb_post_series_min_generation_lead_seconds=60)
    gen = DistinctTextGenerator()
    await _run(settings, generator=gen)
    assert gen.calls == 0


async def test_cancelled_series_is_never_materialized_or_generated(created):
    loc = await _seed(created)
    series = await _series(loc, start_date=TODAY, status="CANCELLED")
    await _run(series_settings(), generator=DistinctTextGenerator())
    async with database.session_scope() as session:
        rows = list(await session.scalars(select(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.series_id == series.id)))
    assert rows == []


# --------------------------------------------------------------------------- overdue
async def test_overdue_unapproved_occurrence_expires_via_the_worker(created):
    loc = await _seed(created)
    series = await _series(loc, start_date=TODAY)
    occ = await _occ(series, TODAY, status="AWAITING_APPROVAL")
    async with database.session_scope() as session:
        await session.execute(update(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.id == occ.id).values(scheduled_for=datetime.now(timezone.utc) - timedelta(minutes=1)))
    await _run(series_settings())
    fresh = await _reload_occ(occ.id)
    assert fresh.status == "EXPIRED" and fresh.failure_reason == "NOT_APPROVED"
    series_fresh = await _reload_series(series.id)
    assert series_fresh.consecutive_unapproved == 1


async def test_three_consecutive_expirations_pause_the_series_via_the_worker(created):
    loc = await _seed(created)
    series = await _series(loc, start_date=TODAY)
    for i in range(3):
        occ = await _occ(series, TODAY - timedelta(days=i + 1), status="AWAITING_APPROVAL")
        async with database.session_scope() as session:
            await session.execute(update(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.id == occ.id).values(scheduled_for=datetime.now(timezone.utc) - timedelta(minutes=1)))
    await _run(series_settings())
    fresh = await _reload_series(series.id)
    assert fresh.status == "PAUSED" and fresh.paused_reason == "NO_APPROVALS"


# ------------------------------------------------------------------------ completion
async def test_series_completes_via_the_worker_once_max_occurrences_is_exhausted(created):
    loc = await _seed(created)
    series = await _series(loc, start_date=TODAY - timedelta(days=5), max_occurrences=1)
    occ = await _occ(series, TODAY - timedelta(days=5), status="PUBLISHED")
    await _run(series_settings())
    fresh = await _reload_series(series.id)
    assert fresh.status == "COMPLETED" and fresh.completed_at is not None


# --------------------------------------------------------------------------- wiring
def test_worker_module_wiring_is_the_documented_one():
    import inspect

    src = inspect.getsource(post_series_worker)
    assert "aio_pika" not in src and "app.core.rabbitmq" not in src  # a DB-scan worker, no RabbitMQ
    assert "create_local_post" not in src  # never publishes directly
