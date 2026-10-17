"""Pause vs generation claim — DETERMINISTIC interleavings (no timing luck).

Each contender runs in its own committed session. The interleavings are forced
by observing Postgres itself: a step waits until the other transaction has
either finished or is blocked on a row lock (`pg_stat_activity.wait_event_type
= 'Lock'`). The invariants, for every ordering:

* the paused series' slot ends CANCELLED (`SERIES_PAUSED`) — never left
  GENERATING / PENDING_GENERATION;
* a claim that loses to the pause gets nothing; no AI generation runs for a
  series that was already paused when the worker checked it;
* a generation that started before the pause committed may finish, but its
  draft is never linked to the slot, scheduled or published.

`test_gmb_post_series_races.test_pause_vs_generation_claim` hits these orderings
only by chance (~13% of runs failed before the fix); these tests force them.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import date, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text

from app.core.redis import redis_client
from app.db.session import database
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_schedule import GmbPostSchedule
from app.models.gmb_post_series import GmbPostSeries, GmbPostSeriesOccurrence
from app.repositories.gmb_post_series_repository import GmbPostSeriesRepository
from tests.conftest import safe_close_redis_client
from tests.series_test_utils import (
    DistinctTextGenerator,
    SeededLocation,
    cleanup,
    graph,
    insert_occurrence,
    insert_series,
    seed_location,
)

pytestmark = pytest.mark.asyncio
TODAY = date.today()
_WAIT_LIMIT_SECONDS = 15.0


@pytest_asyncio.fixture
async def created():
    rows: list[SeededLocation] = []
    yield rows
    async with database.session_scope() as session:
        await cleanup(session, *rows)
    await database.dispose()
    await safe_close_redis_client(redis_client)


async def _seed(created) -> tuple[SeededLocation, GmbPostSeries, GmbPostSeriesOccurrence]:
    async with database.session_scope() as session:
        loc = await seed_location(session)
        series = await insert_series(session, loc, start_date=TODAY)
        occ = await insert_occurrence(session, series, TODAY + timedelta(days=2))
    created.append(loc)
    return loc, series, occ


async def _pause(loc, series, generator=None):
    async with database.session_scope() as session:
        svc = await graph(session, generator=generator or DistinctTextGenerator())
        return await svc.pause(user_id=loc.owner_id, series_id=series.id)


async def _row(model, row_id):
    async with database.session_scope() as session:
        return await session.scalar(select(model).where(model.id == row_id))


async def _count(model, *where) -> int:
    async with database.session_scope() as session:
        return int(await session.scalar(select(func.count()).select_from(model).where(*where)))


async def _until_done_or_lock_wait(task: asyncio.Task, *, exclude_pid: int | None = None) -> str:
    """Returns "done" once `task` finished, or "blocked" once some OTHER backend of
    this database waits on a lock. A condition poll, not a sleep-as-synchronisation:
    it fails loudly instead of guessing if neither happens."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _WAIT_LIMIT_SECONDS
    async with database.session_scope() as probe:
        while loop.time() < deadline:
            if task.done():
                return "done"
            waiting = await probe.scalar(
                text(
                    "select count(*) from pg_stat_activity where datname = current_database() "
                    "and wait_event_type = 'Lock' and pid <> pg_backend_pid() "
                    "and (cast(:exclude as int) is null or pid <> cast(:exclude as int))"
                ),
                {"exclude": exclude_pid},
            )
            if waiting:
                return "blocked"
            await probe.rollback()  # a fresh snapshot of pg_stat_activity each poll
            await asyncio.sleep(0.01)
    raise AssertionError("neither finished nor blocked on a lock within the limit")


async def _assert_cancelled_with_no_linked_work(series, occ) -> None:
    s = await _row(GmbPostSeries, series.id)
    o = await _row(GmbPostSeriesOccurrence, occ.id)
    assert s.status == "PAUSED"
    assert (o.status, o.failure_reason, o.generation_lock_token, o.post_id) == ("CANCELLED", "SERIES_PAUSED", None, None)
    assert await _count(GmbPostSchedule, GmbPostSchedule.gmb_location_id == occ.gmb_location_id) == 0


# --------------------------------------------------------------------- pause wins
async def test_pause_first_then_claim_finds_nothing_and_no_ai_runs(created):
    loc, series, occ = await _seed(created)
    await _pause(loc, series)
    async with database.session_scope() as session:
        assert await GmbPostSeriesRepository(session).claim_generation(occ.id, min_lead=timedelta(seconds=60)) is None
    gen = DistinctTextGenerator()
    async with database.session_scope() as session:
        assert await (await graph(session, generator=gen)).run_generation(occ.id) == "claim_lost"
    assert gen.calls == 0
    await _assert_cancelled_with_no_linked_work(series, occ)


async def test_claim_between_pause_read_and_cancel_loses_to_the_pause(created, monkeypatch):
    """The ordering behind the original flake: pause has read the open slots
    (PENDING_GENERATION) and not yet cancelled them when a worker claims. The claim
    must not slip through; the slot must still end CANCELLED."""
    loc, series, occ = await _seed(created)
    original = GmbPostSeriesRepository.list_open_for_series
    outcome: dict = {}

    async def claim():
        async with database.session_scope() as session:
            outcome["pid"] = await session.scalar(text("select pg_backend_pid()"))
            return await GmbPostSeriesRepository(session).claim_generation(occ.id, min_lead=timedelta(seconds=60))

    async def list_then_race(self, series_id, *args, **kwargs):
        rows = await original(self, series_id, *args, **kwargs)
        if "task" not in outcome:  # first read only: the pause's
            outcome["task"] = asyncio.create_task(claim())
            outcome["state"] = await _until_done_or_lock_wait(outcome["task"])
        return rows

    monkeypatch.setattr(GmbPostSeriesRepository, "list_open_for_series", list_then_race)
    await _pause(loc, series)
    claimed = await outcome["task"]
    monkeypatch.undo()

    assert outcome["state"] == "blocked"  # the claim waited on the pause's row lock
    assert claimed is None  # ...and then found the slot no longer PENDING_GENERATION
    gen = DistinctTextGenerator()
    async with database.session_scope() as session:
        assert await (await graph(session, generator=gen)).run_generation(occ.id) == "claim_lost"
    assert gen.calls == 0
    await _assert_cancelled_with_no_linked_work(series, occ)


# -------------------------------------------------------------------- claim first
async def test_claim_in_flight_when_pause_reads_is_cancelled_after_it_commits(created):
    """The claim's UPDATE is executed but not committed when the pause reads: the
    pause waits for it, then sees GENERATING and cancels it. The worker then sees
    the paused series and runs no AI generation."""
    loc, series, occ = await _seed(created)
    async with database.session_scope() as claim_session:
        claim_pid = await claim_session.scalar(text("select pg_backend_pid()"))
        claimed = await GmbPostSeriesRepository(claim_session).claim_generation(occ.id, min_lead=timedelta(seconds=60))
        assert claimed is not None
        pause_task = asyncio.create_task(_pause(loc, series))
        assert await _until_done_or_lock_wait(pause_task, exclude_pid=claim_pid) == "blocked"
        # leaving the block commits the claim, which releases the pause
    await pause_task

    await _assert_cancelled_with_no_linked_work(series, occ)
    gen = DistinctTextGenerator()
    async with database.session_scope() as session:
        outcome = await (await graph(session, generator=gen))._generate_claimed(claimed)
    assert outcome == "series_inactive"
    assert gen.calls == 0
    assert await _count(GmbPostGenerationAttempt, GmbPostGenerationAttempt.series_occurrence_id == occ.id) == 0
    await _assert_cancelled_with_no_linked_work(series, occ)  # the worker never resurrects the slot


async def test_claim_committed_before_pause_is_cancelled_and_never_generates(created):
    loc, series, occ = await _seed(created)
    async with database.session_scope() as session:
        claimed = await GmbPostSeriesRepository(session).claim_generation(occ.id, min_lead=timedelta(seconds=60))
    assert claimed is not None
    await _pause(loc, series)
    await _assert_cancelled_with_no_linked_work(series, occ)

    gen = DistinctTextGenerator()
    async with database.session_scope() as session:
        outcome = await (await graph(session, generator=gen))._generate_claimed(claimed)
    assert (outcome, gen.calls) == ("series_inactive", 0)
    await _assert_cancelled_with_no_linked_work(series, occ)


async def test_pause_during_an_already_started_generation_never_links_the_draft(created):
    """Work that legitimately started before the pause (the worker saw an ACTIVE
    series) may finish its AI call, but the draft is never linked to the slot,
    approved, scheduled or published, and the slot is not left GENERATING."""
    loc, series, occ = await _seed(created)
    async with database.session_scope() as session:
        claimed = await GmbPostSeriesRepository(session).claim_generation(occ.id, min_lead=timedelta(seconds=60))

    class PausesMidGeneration(DistinctTextGenerator):
        async def generate(self, inputs):
            await _pause(loc, series)  # commits while the AI call is "in flight"
            return await super().generate(inputs)

    gen = PausesMidGeneration()
    async with database.session_scope() as session:
        outcome = await (await graph(session, generator=gen))._generate_claimed(claimed)
    assert (outcome, gen.calls) == ("discarded", 1)
    await _assert_cancelled_with_no_linked_work(series, occ)
    # The finished AI draft is kept as an ordinary, unapproved draft (existing GMB-10G design).
    drafts = await _count(
        GmbPostGenerationAttempt,
        GmbPostGenerationAttempt.series_occurrence_id == occ.id,
        GmbPostGenerationAttempt.workflow_status == "GENERATED",
    )
    assert drafts == 1
    # Stale-claim recovery has nothing to take over: the slot is no longer GENERATING.
    async with database.session_scope() as session:
        stale = await GmbPostSeriesRepository(session).list_stale_generating(ttl=timedelta(0), limit=100)
    assert occ.id not in {occ_id for occ_id, _token in stale}
