"""GMB-10G race conditions — REAL concurrency: every contender runs in its own
committed database session (via the shared `database` engine, same posture as
`test_gmb_post_schedule_races.py`), so the outcome is decided by Postgres row
locking + the conditional UPDATEs, not by mocks. Assertions are the INVARIANTS
(exactly one winner, never both, an honest loser), not a particular winner."""

from __future__ import annotations

import asyncio
import uuid
from datetime import date, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.config import get_settings
from app.core.redis import redis_client
from app.db.session import database
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_schedule import GmbPostSchedule
from app.models.gmb_post_series import GmbPostSeries, GmbPostSeriesOccurrence
from app.repositories.gmb_post_series_repository import GmbPostSeriesRepository
from app.services.gmb_post_publishing_service import GmbPostPublishingService
from sendlo_shared.exceptions import ConflictException
from sendlo_shared.redis import RedisClient
from tests.conftest import safe_close_redis_client
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.image_test_utils import make_store
from tests.series_test_utils import (
    DistinctTextGenerator,
    SeededLocation,
    cleanup,
    graph,
    insert_occurrence,
    insert_series,
    seed_location,
    series_settings,
)

pytestmark = pytest.mark.asyncio

ROUNDS = 6
TODAY = date.today()


@pytest_asyncio.fixture
async def created():
    rows: list[SeededLocation] = []
    yield rows
    async with database.session_scope() as session:
        await cleanup(session, *rows)
    await database.dispose()
    await safe_close_redis_client(redis_client)


async def _both(a, b):
    barrier = asyncio.Barrier(2)

    async def run(fn):
        await barrier.wait()
        return await fn()

    return await asyncio.gather(run(a), run(b))


async def _seed_active(created, **kw) -> tuple[SeededLocation, GmbPostSeries]:
    async with database.session_scope() as session:
        loc = await seed_location(session)
        series = await insert_series(session, loc, start_date=TODAY, **kw)
    created.append(loc)
    return loc, series


async def _occ(series, d, **kw):
    async with database.session_scope() as session:
        s = await session.get(GmbPostSeries, series.id)
        return await insert_occurrence(session, s, d, **kw)


async def _row(model, row_id):
    async with database.session_scope() as session:
        return await session.scalar(select(model).where(model.id == row_id))


async def _claim_generation(occ_id, min_lead=timedelta(seconds=60)):
    async with database.session_scope() as session:
        return await GmbPostSeriesRepository(session).claim_generation(occ_id, min_lead=min_lead)


# ------------------------------------------------------------------ occurrence insert
async def test_concurrent_materialization_never_duplicates_a_slot(created):
    for _ in range(ROUNDS):
        loc, series = await _seed_active(created)

        async def materialize():
            async with database.session_scope() as session:
                svc = await graph(session, generator=DistinctTextGenerator())
                return await svc.materialize_series(series.id)

        a, b = await _both(materialize, materialize)
        async with database.session_scope() as session:
            rows = list(await session.scalars(select(GmbPostSeriesOccurrence.occurrence_date).where(GmbPostSeriesOccurrence.series_id == series.id)))
        assert len(rows) == len(set(rows))  # never a duplicate date, whichever pass "won" more rows


# --------------------------------------------------------------------- generation claim
async def test_two_workers_one_occurrence_exactly_one_claim_wins(created):
    for _ in range(ROUNDS):
        loc, series = await _seed_active(created)
        occ = await _occ(series, TODAY + timedelta(days=2))
        a, b = await _both(lambda: _claim_generation(occ.id), lambda: _claim_generation(occ.id))
        assert [a is not None, b is not None].count(True) == 1
        row = await _row(GmbPostSeriesOccurrence, occ.id)
        assert row.status == "GENERATING" and row.generation_lock_token == (a or b).generation_lock_token


async def test_pause_vs_generation_claim(created):
    """Per the locked design (GMB-10G §53): pause is allowed to cancel a
    GENERATING occurrence (it is not PUBLISHING) even if a claim won the race —
    generation then completes under its own token but its `_generate_claimed`
    finishing CAS (`from_statuses=(GENERATING,)`) fails against the now-CANCELLED
    row, so the draft is DISCARDED rather than becoming an active occurrence."""
    for _ in range(ROUNDS):
        loc, series = await _seed_active(created)
        occ = await _occ(series, TODAY + timedelta(days=2))

        async def pause():
            async with database.session_scope() as session:
                svc = await graph(session)
                return await svc.pause(user_id=loc.owner_id, series_id=series.id)

        _p, claimed = await _both(pause, lambda: _claim_generation(occ.id))
        row = await _row(GmbPostSeriesOccurrence, occ.id)
        assert row.status == "CANCELLED" and row.failure_reason == "SERIES_PAUSED"
        if claimed is not None:  # the claim also won: its own completion must never resurrect the slot
            async with database.session_scope() as session:
                svc = await graph(session, generator=DistinctTextGenerator())
                outcome = await svc._generate_claimed(claimed)
            # "series_inactive" (the series-eligibility check trips first) or
            # "discarded" (the final CAS loses against the already-CANCELLED row) —
            # both are safe terminal outcomes of this exact race, never a resurrection.
            assert outcome in ("series_inactive", "discarded")
            final = await _row(GmbPostSeriesOccurrence, occ.id)
            assert final.status == "CANCELLED"  # never flipped back to AWAITING_APPROVAL


async def test_cancel_vs_generation_claim(created):
    for _ in range(ROUNDS):
        loc, series = await _seed_active(created)
        occ = await _occ(series, TODAY + timedelta(days=2))

        async def cancel():
            async with database.session_scope() as session:
                svc = await graph(session)
                return await svc.cancel(user_id=loc.owner_id, series_id=series.id)

        await _both(cancel, lambda: _claim_generation(occ.id))
        row = await _row(GmbPostSeriesOccurrence, occ.id)
        assert row.status in ("CANCELLED", "GENERATING")  # never left ambiguous / never both


async def test_skip_vs_generation_claim(created):
    """`skip()` is explicitly allowed to interrupt a GENERATING occurrence (it
    retries its CAS against whatever status it actually observes), so — unlike
    a claim racing PUBLISHING — the occurrence ends SKIPPED regardless of which
    side's write reaches Postgres first."""
    for _ in range(ROUNDS):
        loc, series = await _seed_active(created)
        occ = await _occ(series, TODAY + timedelta(days=2))

        async def skip():
            async with database.session_scope() as session:
                svc = await graph(session)
                try:
                    return await svc.skip(user_id=loc.owner_id, series_id=series.id, occurrence_id=occ.id)
                except ConflictException:
                    return "conflict"

        _s, claimed = await _both(skip, lambda: _claim_generation(occ.id))
        row = await _row(GmbPostSeriesOccurrence, occ.id)
        assert row.status == "SKIPPED" and row.failure_reason == "OWNER_SKIPPED"
        if claimed is not None:
            async with database.session_scope() as session:
                svc = await graph(session, generator=DistinctTextGenerator())
                outcome = await svc._generate_claimed(claimed)
            assert outcome == "discarded"


# ---------------------------------------------------------- approval vs schedule backstop
async def _prepare_awaiting_approval(created):
    """A series occurrence whose draft is generated and APPROVED, but not yet
    scheduled — the exact precondition `schedule_occurrence`/publish-now race
    against."""
    loc, series = await _seed_active(created)
    occ = await _occ(series, TODAY + timedelta(days=2))
    async with database.session_scope() as session:
        s_svc = await graph(session, generator=DistinctTextGenerator())
        claimed = await GmbPostSeriesRepository(session).claim_generation(occ.id, min_lead=timedelta(seconds=60))
        await session.commit()
        await s_svc._generate_claimed(claimed)
    fresh = await _row(GmbPostSeriesOccurrence, occ.id)
    async with database.session_scope() as session:
        svc = await graph(session)
        # A FRESH RedisClient, never the process-wide `redis_client` singleton —
        # see `tests.conftest.safe_close_redis_client`'s docstring: a client used
        # by a service constructed HERE lives and dies within THIS test's own
        # event loop, exactly like `graph()`'s own `redis or RedisClient(...)`.
        pub = GmbPostPublishingService(
            db=session, settings=series_settings(), redis_client=RedisClient(get_settings().redis_url),
            location_repo=svc._locations, context_repo=svc._contexts, account_repo=svc._accounts,
            attempt_repo=svc._attempts, oauth_service=None, google_client=None, schedule_repo=svc._schedule_repo,
        )
        await pub.approve(user_id=loc.owner_id, post_id=fresh.post_id)
    return loc, series, fresh


async def test_approval_hook_vs_worker_backstop_never_double_schedules(created):
    for _ in range(3):
        loc, series, occ = await _prepare_awaiting_approval(created)

        async def hook():
            async with database.session_scope() as session:
                svc = await graph(session)
                return await svc.schedule_occurrence(occ.id)

        async def backstop():
            async with database.session_scope() as session:
                svc = await graph(session)
                return await svc.schedule_approved(limit=10)

        await _both(hook, backstop)
        async with database.session_scope() as session:
            count = len(list(await session.scalars(select(GmbPostSchedule).where(GmbPostSchedule.post_id == occ.post_id))))
        assert count == 1  # never a duplicate schedule


# ----------------------------------------------------------- schedule creation vs publish-now
async def test_schedule_creation_vs_publish_now(created):
    """`schedule_occurrence` (the approval hook/backstop) races an owner
    publish-now on the SAME post. Whichever commits first wins; the other
    either no-ops (a schedule already exists to publish-now-supersede) or the
    post is simply already PUBLISHED by the time the schedule call runs — in
    no case does the post end up published twice or with two live schedules."""
    for _ in range(3):
        loc, series, occ = await _prepare_awaiting_approval(created)

        async def schedule():
            async with database.session_scope() as session:
                svc = await graph(session)
                return await svc.schedule_occurrence(occ.id)

        async def publish_now():
            async with database.session_scope() as session:
                from app.repositories.oauth_state_repository import OAuthStateRepository
                from app.services.oauth_service import GmbOAuthService

                svc = await graph(session)
                client = FakeGoogleBusinessProfileClient()
                oauth = GmbOAuthService(
                    settings=series_settings(), oauth_state_repo=OAuthStateRepository(session),
                    gmb_account_repo=svc._accounts, google_client=client,
                )
                # A FRESH RedisClient here too — see the identical note above.
                pub = GmbPostPublishingService(
                    db=session, settings=series_settings(), redis_client=RedisClient(get_settings().redis_url),
                    location_repo=svc._locations, context_repo=svc._contexts, account_repo=svc._accounts,
                    attempt_repo=svc._attempts, oauth_service=oauth, google_client=client, schedule_repo=svc._schedule_repo,
                )
                try:
                    await pub.publish(user_id=loc.owner_id, post_id=occ.post_id)
                    return "published"
                except ConflictException:
                    return "conflict"

        await _both(schedule, publish_now)
        async with database.session_scope() as session:
            post = await session.get(GmbPostGenerationAttempt, occ.post_id)
            active_schedules = len(list(await session.scalars(
                select(GmbPostSchedule).where(GmbPostSchedule.post_id == occ.post_id, GmbPostSchedule.status.in_(("SCHEDULED", "PUBLISHING")))
            )))
        assert post.workflow_status in ("APPROVED", "PUBLISHED")
        assert active_schedules <= 1  # never two live schedules for the same post


# ------------------------------------------------------------------- series edit vs materialize
async def test_series_edit_vs_materialization(created):
    for _ in range(ROUNDS):
        loc, series = await _seed_active(created, local_time="09:00")

        async def edit():
            async with database.session_scope() as session:
                svc = await graph(session)
                try:
                    return await svc.update(user_id=loc.owner_id, series_id=series.id, version=1, changes={"local_time": "15:00"})
                except ConflictException:
                    return "conflict"

        async def materialize():
            async with database.session_scope() as session:
                svc = await graph(session, generator=DistinctTextGenerator())
                return await svc.materialize_series(series.id)

        await _both(edit, materialize)
        async with database.session_scope() as session:
            rows = list(await session.scalars(select(GmbPostSeriesOccurrence.occurrence_date).where(GmbPostSeriesOccurrence.series_id == series.id)))
        assert len(rows) == len(set(rows))  # still no duplicate slot dates despite the race


# --------------------------------------------------------------- pause vs schedule execution
async def test_pause_vs_schedule_claim(created):
    """The 10F schedule's own atomic claim (what the schedule worker uses) races
    a series pause (which cancels the schedule via the SAME CAS repository
    method). Exactly one of them wins; the loser observes it cleanly — never a
    claimed-AND-cancelled schedule."""
    for _ in range(6):
        loc, series, occ = await _prepare_awaiting_approval(created)
        async with database.session_scope() as session:
            svc = await graph(session)
            await svc.schedule_occurrence(occ.id)
        fresh = await _row(GmbPostSeriesOccurrence, occ.id)
        assert fresh.schedule_id is not None
        # make the schedule DUE so the claim below is realistic
        async with database.session_scope() as session:
            from sqlalchemy import update as sa_update
            from datetime import datetime, timezone as tz

            await session.execute(sa_update(GmbPostSchedule).where(GmbPostSchedule.id == fresh.schedule_id).values(
                scheduled_for=datetime.now(tz.utc) - timedelta(minutes=1)
            ))

        async def pause():
            async with database.session_scope() as session:
                svc = await graph(session)
                return await svc.pause(user_id=loc.owner_id, series_id=series.id)

        async def claim():
            async with database.session_scope() as session:
                from app.repositories.gmb_post_schedule_repository import GmbPostScheduleRepository

                row = await GmbPostScheduleRepository(session).claim(fresh.schedule_id, grace=timedelta(minutes=15))
                await session.commit()
                return row

        _p, claimed = await _both(pause, claim)
        sched = await _row(GmbPostSchedule, fresh.schedule_id)
        if claimed is not None:
            assert sched.status == "PUBLISHING"  # the worker won: pause could not cancel it underneath
        else:
            assert sched.status == "CANCELLED" and sched.failure_reason == "SERIES_PAUSED"
        series_fresh = await _row(GmbPostSeries, series.id)
        assert series_fresh.status == "PAUSED"
