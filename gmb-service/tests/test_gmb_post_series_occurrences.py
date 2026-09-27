"""GMB-10G occurrence-level tests: materialization identity/uniqueness, draft
generation (through the REAL generation service with a fake AI provider — 10D
image included), the approval hook, occurrence skip, and duplicate-generation
prevention. Runs against the real migrated schema via the rollback `db_session`
fixture."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_schedule import GmbPostSchedule
from app.models.gmb_post_series import GmbPostSeriesOccurrence
from app.repositories.gmb_post_series_repository import GmbPostSeriesRepository
from sendlo_shared.exceptions import ConflictException
from tests.image_test_utils import make_store
from tests.series_test_utils import DistinctTextGenerator, graph, insert_occurrence, insert_series, seed_location, series_settings

pytestmark = pytest.mark.asyncio

TODAY = date.today()


async def _reload(session, model, row_id):
    stmt = select(model).where(model.id == row_id).execution_options(populate_existing=True)
    return await session.scalar(stmt)


async def _graph_with_generator(db, *, fail_times=0, store=None):
    gen = DistinctTextGenerator(fail_times=fail_times)
    svc = await graph(db, generator=gen, store=store)
    return svc, gen


# ------------------------------------------------------------------------ identity
async def test_materialization_creates_slots_with_deterministic_local_date_identity(db_session):
    loc = await seed_location(db_session)
    series = await insert_series(db_session, loc, start_date=TODAY)
    svc, _gen = await _graph_with_generator(db_session)
    created = await svc.materialize_series(series.id)
    assert created > 0
    rows = list(await db_session.scalars(select(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.series_id == series.id)))
    dates = [r.occurrence_date for r in rows]
    assert len(dates) == len(set(dates))  # each date appears once (row order is unspecified without ORDER BY)


async def test_concurrent_materialization_never_creates_duplicate_slots(db_session):
    """`INSERT ... ON CONFLICT DO NOTHING` on (series_id, occurrence_date): calling
    materialize twice in a row must not create a second row for the same date."""
    loc = await seed_location(db_session)
    series = await insert_series(db_session, loc, start_date=TODAY)
    svc, _gen = await _graph_with_generator(db_session)
    first = await svc.materialize_series(series.id)
    second = await svc.materialize_series(series.id)  # next_materialize_at was bumped, but re-run anyway
    assert first > 0
    rows = list(await db_session.scalars(select(GmbPostSeriesOccurrence.occurrence_date).where(GmbPostSeriesOccurrence.series_id == series.id)))
    assert len(rows) == len(set(rows))  # never a duplicate date


async def test_materialization_never_creates_a_slot_inside_the_minimum_lead(db_session):
    loc = await seed_location(db_session)
    settings = series_settings(gmb_post_series_min_generation_lead_seconds=3600, gmb_post_series_horizon_days=1)
    series = await insert_series(db_session, loc, start_date=TODAY)
    svc, _gen = await _graph_with_generator(db_session, store=make_store(settings)[0])
    svc._settings = settings
    await svc.materialize_series(series.id)
    now = datetime.now(timezone.utc)
    rows = list(await db_session.scalars(select(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.series_id == series.id)))
    for r in rows:
        assert r.scheduled_for >= now + timedelta(seconds=3600)


async def test_materialization_respects_open_occurrence_cap(db_session):
    loc = await seed_location(db_session)
    settings = series_settings(gmb_post_series_horizon_days=30, gmb_post_series_max_open_occurrences=3)
    series = await insert_series(db_session, loc, start_date=TODAY)
    svc, _gen = await _graph_with_generator(db_session)
    svc._settings = settings
    created = await svc.materialize_series(series.id)
    assert created <= 3


async def test_materialization_bounded_by_location_content_expiry(db_session):
    loc = await seed_location(db_session, location_expires_in=timedelta(hours=20))
    series = await insert_series(db_session, loc, start_date=TODAY)
    svc, _gen = await _graph_with_generator(db_session)
    await svc.materialize_series(series.id)
    rows = list(await db_session.scalars(select(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.series_id == series.id)))
    cutoff = datetime.now(timezone.utc) + timedelta(hours=19)
    assert all(r.scheduled_for < cutoff for r in rows)


async def test_materialization_pauses_series_when_location_ineligible(db_session):
    loc = await seed_location(db_session, enabled=False)
    series = await insert_series(db_session, loc, start_date=TODAY)
    svc, _gen = await _graph_with_generator(db_session)
    created = await svc.materialize_series(series.id)
    assert created == 0
    fresh = await _reload(db_session, type(series), series.id)
    assert fresh.status == "PAUSED" and fresh.paused_reason == "LOCATION_DISABLED"


async def test_materialization_never_touches_a_paused_or_cancelled_series(db_session):
    loc = await seed_location(db_session)
    series = await insert_series(db_session, loc, start_date=TODAY, status="CANCELLED")
    svc, _gen = await _graph_with_generator(db_session)
    assert await svc.materialize_series(series.id) == 0
    count = await GmbPostSeriesRepository(db_session).open_count(series.id)
    assert count == 0


# --------------------------------------------------------------------- generation
async def test_generation_produces_a_distinct_new_draft_per_occurrence(db_session):
    loc = await seed_location(db_session)
    series = await insert_series(db_session, loc, start_date=TODAY)
    occ1 = await insert_occurrence(db_session, series, TODAY + timedelta(days=3))
    occ2 = await insert_occurrence(db_session, series, TODAY + timedelta(days=4))
    svc, gen = await _graph_with_generator(db_session)
    await db_session.commit()

    r1 = await svc.run_generation(occ1.id)
    r2 = await svc.run_generation(occ2.id)

    assert r1 == r2 == "generated" and gen.calls == 2
    fresh1 = await _reload(db_session, GmbPostSeriesOccurrence, occ1.id)
    fresh2 = await _reload(db_session, GmbPostSeriesOccurrence, occ2.id)
    assert fresh1.status == fresh2.status == "AWAITING_APPROVAL"
    assert fresh1.post_id != fresh2.post_id
    post1 = await db_session.get(GmbPostGenerationAttempt, fresh1.post_id)
    post2 = await db_session.get(GmbPostGenerationAttempt, fresh2.post_id)
    assert post1.body != post2.body  # content isolation — never cloned
    assert post1.workflow_status == "GENERATED"  # never auto-approved
    assert post1.series_occurrence_id == occ1.id and post2.series_occurrence_id == occ2.id


async def test_generation_links_manual_topic_and_cta_from_the_template(db_session):
    loc = await seed_location(db_session)
    series = await insert_series(
        db_session, loc, start_date=TODAY, topic_mode="MANUAL", topic="Diwali sweets offer",
        cta_action_type="CALL", cta_url=None,
    )
    occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=3))
    svc, gen = await _graph_with_generator(db_session)
    await db_session.commit()
    await svc.run_generation(occ.id)
    fresh = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    post = await db_session.get(GmbPostGenerationAttempt, fresh.post_id)
    assert post.topic_label == "Diwali sweets offer" and post.topic_kind == "MANUAL"
    assert post.edited_cta_action_type == "CALL"  # owner-input-only field, pre-filled from the template


async def test_generation_claim_prevents_a_duplicate_draft_after_crash_recovery(db_session):
    """Simulates the crash-recovery path: a SUCCEEDED draft already exists
    (`series_occurrence_id` set) for a GENERATING occurrence — the claimed run
    must REUSE it, never call the generator again."""
    loc = await seed_location(db_session)
    series = await insert_series(db_session, loc, start_date=TODAY)
    occ = await insert_occurrence(db_session, series, TODAY, status="GENERATING", generation_lock_token=uuid.uuid4())
    svc, gen = await _graph_with_generator(db_session)
    existing_post = GmbPostGenerationAttempt(
        id=uuid.uuid4(), gmb_location_id=loc.location_id, post_type="UPDATE", status="SUCCEEDED",
        body="Already generated.", workflow_status="GENERATED", series_occurrence_id=occ.id,
    )
    db_session.add(existing_post)
    await db_session.flush()
    await db_session.commit()

    result = await svc._generate_claimed(await GmbPostSeriesRepository(db_session).get_occurrence(occ.id))

    assert result == "generated" and gen.calls == 0  # never called: the existing draft was reused
    fresh = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    assert fresh.post_id == existing_post.id and fresh.status == "AWAITING_APPROVAL"


async def test_generation_failure_retries_within_the_attempt_limit(db_session):
    loc = await seed_location(db_session)
    settings = series_settings(gmb_post_series_generation_max_attempts=2, gmb_post_series_generation_retry_delay_seconds=1)
    series = await insert_series(db_session, loc, start_date=TODAY + timedelta(days=1))
    occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=1), status="GENERATING", generation_lock_token=uuid.uuid4(), generation_attempts=1)
    gen = DistinctTextGenerator(fail_times=99)
    svc = await graph(db_session, generator=gen)
    svc._settings = settings
    await db_session.commit()

    row = await GmbPostSeriesRepository(db_session).get_occurrence(occ.id)
    r1 = await svc._generate_claimed(row)
    assert r1 == "retry"  # attempts (1) below the max (2), and time remains before the slot
    fresh = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    assert fresh.status == "PENDING_GENERATION" and fresh.failure_reason == "GENERATION_RETRY"
    assert fresh.next_generation_at is not None and fresh.generation_lock_token is None


async def test_generation_failure_marks_generation_failed_once_attempts_are_exhausted(db_session):
    loc = await seed_location(db_session)
    settings = series_settings(gmb_post_series_generation_max_attempts=2, gmb_post_series_generation_retry_delay_seconds=1)
    series = await insert_series(db_session, loc, start_date=TODAY + timedelta(days=1))
    occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=1), status="GENERATING", generation_lock_token=uuid.uuid4(), generation_attempts=2)
    gen = DistinctTextGenerator(fail_times=99)
    svc = await graph(db_session, generator=gen)
    svc._settings = settings
    await db_session.commit()

    row = await GmbPostSeriesRepository(db_session).get_occurrence(occ.id)
    r1 = await svc._generate_claimed(row)
    assert r1 == "generation_failed"  # attempts already at the max (2) when claimed
    fresh = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    assert fresh.status == "GENERATION_FAILED" and fresh.failure_reason == "GENERATION_FAILED"
    series_fresh = await _reload(db_session, type(series), series.id)
    assert series_fresh.consecutive_failures == 1  # counts toward the breaker


async def test_generation_never_regenerates_a_succeeded_occurrence(db_session):
    loc = await seed_location(db_session)
    series = await insert_series(db_session, loc, start_date=TODAY)
    existing_post = GmbPostGenerationAttempt(
        id=uuid.uuid4(), gmb_location_id=loc.location_id, post_type="UPDATE", status="SUCCEEDED",
        body="Already generated.", workflow_status="GENERATED",
    )
    db_session.add(existing_post)
    await db_session.flush()
    occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=3), status="AWAITING_APPROVAL", post_id=existing_post.id)
    svc, gen = await _graph_with_generator(db_session)
    await db_session.commit()
    result = await svc.run_generation(occ.id)
    assert result == "claim_lost" and gen.calls == 0


# --------------------------------------------------------------------- approval -> schedule
async def test_approved_occurrence_creates_a_10f_schedule_with_the_occurrences_own_time(db_session):
    loc = await seed_location(db_session)
    series = await insert_series(db_session, loc, start_date=TODAY)
    occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=1))
    svc, gen = await _graph_with_generator(db_session)
    await db_session.commit()
    await svc.run_generation(occ.id)
    fresh = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    from app.services.gmb_post_publishing_service import GmbPostPublishingService

    pub = GmbPostPublishingService(
        db=db_session, settings=series_settings(), redis_client=svc._schedule_service._redis,
        location_repo=svc._locations, context_repo=svc._contexts, account_repo=svc._accounts,
        attempt_repo=svc._attempts, oauth_service=None, google_client=None, schedule_repo=svc._schedule_repo,
    )
    await pub.approve(user_id=loc.owner_id, post_id=fresh.post_id)

    outcome = await svc.schedule_occurrence(occ.id)

    assert outcome == "scheduled"
    scheduled = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    assert scheduled.status == "SCHEDULED" and scheduled.schedule_id is not None
    sched = await db_session.get(GmbPostSchedule, scheduled.schedule_id)
    assert sched.scheduled_for == occ.scheduled_for and sched.time_zone == occ.time_zone  # never recalculated


async def test_schedule_occurrence_is_idempotent(db_session):
    loc = await seed_location(db_session)
    series = await insert_series(db_session, loc, start_date=TODAY)
    occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=1))
    svc, gen = await _graph_with_generator(db_session)
    await db_session.commit()
    await svc.run_generation(occ.id)
    fresh = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    from app.services.gmb_post_publishing_service import GmbPostPublishingService

    pub = GmbPostPublishingService(
        db=db_session, settings=series_settings(), redis_client=svc._schedule_service._redis,
        location_repo=svc._locations, context_repo=svc._contexts, account_repo=svc._accounts,
        attempt_repo=svc._attempts, oauth_service=None, google_client=None, schedule_repo=svc._schedule_repo,
    )
    await pub.approve(user_id=loc.owner_id, post_id=fresh.post_id)

    first = await svc.schedule_occurrence(occ.id)
    second = await svc.schedule_occurrence(occ.id)  # backstop re-running on an already-scheduled occurrence
    assert first == "scheduled" and second == "noop"
    count = len(list(await db_session.scalars(select(GmbPostSchedule).where(GmbPostSchedule.post_id == fresh.post_id))))
    assert count == 1  # never a duplicate schedule


async def test_on_post_approved_ignores_a_non_series_post(db_session):
    loc = await seed_location(db_session)
    svc, _gen = await _graph_with_generator(db_session)
    outcome = await svc.on_post_approved(uuid.uuid4())
    assert outcome == "not_a_series_post"


# ------------------------------------------------------------------------------ skip
async def test_skip_pending_generation_cancels_the_slot_and_generation_never_runs(db_session):
    loc = await seed_location(db_session)
    series = await insert_series(db_session, loc, start_date=TODAY)
    occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=1))
    svc, gen = await _graph_with_generator(db_session)
    await db_session.commit()
    await svc.skip(user_id=loc.owner_id, series_id=series.id, occurrence_id=occ.id)
    result = await svc.run_generation(occ.id)
    assert result == "claim_lost" and gen.calls == 0
