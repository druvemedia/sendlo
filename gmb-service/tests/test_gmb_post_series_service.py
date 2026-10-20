"""GMB-10G service-level tests for `GmbPostSeriesService` against the real
migrated `gmb` schema via the rollback `db_session` fixture: creation, validation,
the active-series cap, updates/CAS, pause/resume/cancel, skip, and ownership.
Google/AI/storage are faked; publication goes through the real 10F service (no
Google network — `FakeGoogleBusinessProfileClient`)."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update


async def _reload(session, model, row_id):
    """`session.get()` returns a stale cached object after a raw
    `synchronize_session=False` UPDATE (the CAS pattern every mutation here uses) —
    this re-reads from the database instead."""
    stmt = select(model).where(model.id == row_id).execution_options(populate_existing=True)
    return await session.scalar(stmt)

from app.models.business_context import GmbBusinessContext
from app.models.gmb_location import GmbLocation
from app.models.gmb_post_series import GmbPostSeries, GmbPostSeriesOccurrence
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException
from tests.series_test_utils import graph, insert_occurrence, insert_series, seed_location, series_settings, start_date_in

pytestmark = pytest.mark.asyncio

TODAY = date.today()


def _create_data(**kw):
    d = dict(frequency_unit="DAY", interval=1, weekdays=[], local_time="09:00", time_zone="UTC",
              start_date=TODAY, end_date=None, max_occurrences=None, template={})
    d.update(kw)
    return d


async def _loc(db, **kw):
    return await seed_location(db, **kw)


# ------------------------------------------------------------------------- create
async def test_create_persists_the_pattern_and_starts_active(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    row = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    assert row.status == "ACTIVE" and row.version == 1 and row.pattern_version == 1
    assert row.frequency_unit == "DAY" and row.interval_count == 1 and row.time_zone == "UTC"
    assert row.start_date == TODAY and row.consecutive_failures == 0 and row.consecutive_unapproved == 0


async def test_create_weekly_requires_weekdays(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    with pytest.raises(ValidationException):
        await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(frequency_unit="WEEK", weekdays=[]))
    row = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(frequency_unit="WEEK", weekdays=["MON", "WED"]))
    assert sorted(row.weekdays) == [0, 2]


@pytest.mark.parametrize("interval", [0, 31])
async def test_create_invalid_interval_is_rejected(db_session, interval):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    with pytest.raises(ValidationException):
        await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(interval=interval))


async def test_create_invalid_weekday_name_is_rejected(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    with pytest.raises(ValidationException):
        await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(frequency_unit="WEEK", weekdays=["FUNDAY"]))


@pytest.mark.parametrize("bad", [{"start_date": TODAY, "end_date": TODAY - timedelta(days=1)}, {"end_date": TODAY, "max_occurrences": 5}])
async def test_create_invalid_date_ranges(db_session, bad):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    with pytest.raises(ValidationException):
        await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(**bad))


async def test_create_max_occurrences_upper_bound(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    with pytest.raises(ValidationException):
        await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(max_occurrences=367))
    row = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(max_occurrences=366))
    assert row.max_occurrences == 366


async def test_create_start_date_in_the_past_is_rejected(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    with pytest.raises(ValidationException):
        await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(start_date=TODAY - timedelta(days=1)))


async def test_create_manual_topic_mode_requires_topic_auto_forbids_it(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    with pytest.raises(ValidationException):
        await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(template={"topic_mode": "MANUAL"}))
    with pytest.raises(ValidationException):
        await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(template={"topic_mode": "AUTO", "topic": "Diwali"}))
    row = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(template={"topic_mode": "MANUAL", "topic": "Diwali offer"}))
    assert row.topic_mode == "MANUAL" and row.topic == "Diwali offer"


async def test_create_cta_uses_existing_structured_validation(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    with pytest.raises(ValidationException):  # CALL must never carry a url
        await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(template={"cta_action_type": "CALL", "cta_url": "https://x.com"}))
    with pytest.raises(ValidationException):  # every other type requires one
        await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(template={"cta_action_type": "BOOK"}))
    row = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(template={"cta_action_type": "CALL"}))
    assert row.cta_action_type == "CALL" and row.cta_url is None


async def test_create_timezone_defaults_from_context_then_422_if_absent(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    # The series falls back to the context's Asia/Kolkata, so its start date must be valid THERE —
    # on the database clock, which is the one `create` validates against.
    from app.repositories.gmb_post_series_repository import GmbPostSeriesRepository

    start = start_date_in("Asia/Kolkata", now=await GmbPostSeriesRepository(db_session).db_now())
    with pytest.raises(ValidationException, match="time_zone is required"):
        await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(time_zone=None, start_date=start))
    db_session.add(GmbBusinessContext(gmb_location_id=loc.location_id, time_zone="Asia/Kolkata"))
    await db_session.flush()
    row = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(time_zone=None, start_date=start))
    assert row.time_zone == "Asia/Kolkata" and row.start_date == start


@pytest.mark.parametrize("utc_time", ["00:00", "12:00", "18:29", "18:30", "18:37", "23:59"])
async def test_start_date_in_is_valid_in_the_series_timezone_at_any_utc_time(utc_time):
    """Regression (C2.1): the runner's UTC date is "yesterday" in Asia/Kolkata from 18:30 UTC."""
    from app.services.series_recurrence import local_today

    hour, minute = map(int, utc_time.split(":"))
    now = datetime(2026, 10, 20, hour, minute, tzinfo=timezone.utc)
    kolkata_today = local_today(now, "Asia/Kolkata")
    assert start_date_in("Asia/Kolkata", now=now) == kolkata_today + timedelta(days=1)
    # Exactly the window the old `date.today()` start date fell into.
    assert (now.date() < kolkata_today) == (utc_time >= "18:30")


async def test_create_invalid_timezone_rejected(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    for bad in ("+05:30", "IST", "Mars/Olympus"):
        with pytest.raises(ValidationException):
            await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(time_zone=bad))


async def test_create_disabled_location_or_disconnected_account_rejected(db_session):
    loc = await _loc(db_session, enabled=False)
    svc = await graph(db_session)
    with pytest.raises(ConflictException):
        await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    loc2 = await _loc(db_session, connected=False)
    with pytest.raises(ConflictException):
        await svc.create(user_id=loc2.owner_id, location_id=loc2.location_id, data=_create_data())


async def test_create_expired_location_content_rejected(db_session):
    loc = await _loc(db_session, location_expires_in=timedelta(seconds=-5))
    svc = await graph(db_session)
    with pytest.raises(ConflictException):
        await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())


async def test_create_rejects_missing_location(db_session):
    svc = await graph(db_session)
    with pytest.raises(NotFoundException):
        await svc.create(user_id=uuid.uuid4(), location_id=uuid.uuid4(), data=_create_data())


# --------------------------------------------------------------- active-series cap
async def test_third_series_at_a_location_is_rejected(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(local_time="10:00"))
    await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(local_time="11:00"))
    with pytest.raises(ConflictException) as exc:
        await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(local_time="12:00"))
    assert "at most 3" in str(exc.value.message)


async def test_cap_counts_only_active_series(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    a = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(local_time="10:00"))
    await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(local_time="11:00"))
    await svc.cancel(user_id=loc.owner_id, series_id=a.id)
    fourth = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(local_time="12:00"))
    assert fourth.status == "ACTIVE"


# ------------------------------------------------------------------------- reads
async def test_get_and_list_are_owner_scoped(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    row = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    got = await svc.get(user_id=loc.owner_id, series_id=row.id)
    assert got.id == row.id
    rows, total = await svc.list_for_location(user_id=loc.owner_id, location_id=loc.location_id, offset=0, limit=10)
    assert total == 1 and rows[0].id == row.id
    with pytest.raises(NotFoundException):
        await svc.get(user_id=uuid.uuid4(), series_id=row.id)


async def test_cross_user_and_cross_location_access_is_404(db_session):
    loc = await _loc(db_session)
    other = await _loc(db_session)
    svc = await graph(db_session)
    row = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    with pytest.raises(NotFoundException):
        await svc.get(user_id=other.owner_id, series_id=row.id)
    with pytest.raises(NotFoundException):
        await svc.list_for_location(user_id=other.owner_id, location_id=loc.location_id, offset=0, limit=10)
    with pytest.raises(NotFoundException):
        await svc.pause(user_id=other.owner_id, series_id=row.id)
    with pytest.raises(NotFoundException):
        await svc.cancel(user_id=other.owner_id, series_id=row.id)


# --------------------------------------------------------------------------- update
async def test_update_pattern_change_bumps_both_versions(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    row = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    updated = await svc.update(user_id=loc.owner_id, series_id=row.id, version=1, changes={"local_time": "10:30"})
    assert updated.version == 2 and updated.pattern_version == 2 and updated.local_time == "10:30"


async def test_update_template_only_does_not_bump_pattern_version(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    row = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    updated = await svc.update(user_id=loc.owner_id, series_id=row.id, version=1, changes={"template": {"cta_text": "Call now"}})
    assert updated.version == 2 and updated.pattern_version == 1 and updated.cta_text == "Call now"


async def test_update_stale_version_is_409(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    row = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    await svc.update(user_id=loc.owner_id, series_id=row.id, version=1, changes={"local_time": "10:00"})
    with pytest.raises(ConflictException):
        await svc.update(user_id=loc.owner_id, series_id=row.id, version=1, changes={"local_time": "11:00"})


async def test_update_end_date_clears_max_occurrences_and_vice_versa(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    row = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(max_occurrences=10))
    updated = await svc.update(user_id=loc.owner_id, series_id=row.id, version=1, changes={"end_date": TODAY + timedelta(days=20)})
    assert updated.end_date is not None and updated.max_occurrences is None


async def test_update_switching_to_weekly_without_weekdays_is_rejected(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    row = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    with pytest.raises(ValidationException):
        await svc.update(user_id=loc.owner_id, series_id=row.id, version=1, changes={"frequency_unit": "WEEK"})
    ok = await svc.update(user_id=loc.owner_id, series_id=row.id, version=1, changes={"frequency_unit": "WEEK", "weekdays": ["TUE"]})
    assert ok.frequency_unit == "WEEK" and ok.weekdays == [1]


async def test_update_start_date_is_immutable(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    row = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    with pytest.raises(Exception):  # start_date is not a field on GmbPostSeriesUpdateRequest at all
        from app.schemas.post_series import GmbPostSeriesUpdateRequest
        GmbPostSeriesUpdateRequest(version=1, start_date=TODAY + timedelta(days=1))


async def test_update_requires_active_series(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    row = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    await svc.pause(user_id=loc.owner_id, series_id=row.id)
    with pytest.raises(ConflictException):
        await svc.update(user_id=loc.owner_id, series_id=row.id, version=1, changes={"local_time": "10:00"})


async def test_update_pattern_change_cancels_future_scheduled_slot_not_published(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    series = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    future = await insert_occurrence(db_session, series, TODAY + timedelta(days=10), status="AWAITING_APPROVAL")
    published = await insert_occurrence(db_session, series, TODAY + timedelta(days=1), status="PUBLISHED")
    await svc.update(user_id=loc.owner_id, series_id=series.id, version=1, changes={"local_time": "14:00"})
    fresh_future = await _reload(db_session, GmbPostSeriesOccurrence, future.id)
    fresh_published = await _reload(db_session, GmbPostSeriesOccurrence, published.id)
    assert fresh_future.scheduled_local.endswith("T14:00")
    assert fresh_published.status == "PUBLISHED" and fresh_published.scheduled_local == published.scheduled_local  # untouched


# --------------------------------------------------------------------- pause/resume
async def test_pause_is_idempotent_and_stops_open_occurrences(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    series = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=5))
    a = await svc.pause(user_id=loc.owner_id, series_id=series.id)
    b = await svc.pause(user_id=loc.owner_id, series_id=series.id)
    assert a.status == b.status == "PAUSED" and a.paused_reason == "OWNER"
    fresh = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    assert fresh.status == "CANCELLED" and fresh.failure_reason == "SERIES_PAUSED"


async def test_pause_never_touches_a_publishing_occurrence(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    series = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=1), status="PUBLISHING")
    await svc.pause(user_id=loc.owner_id, series_id=series.id)
    fresh = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    assert fresh.status == "PUBLISHING"


async def test_completed_or_cancelled_series_cannot_be_paused(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    series = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    await svc.cancel(user_id=loc.owner_id, series_id=series.id)
    with pytest.raises(ConflictException):
        await svc.pause(user_id=loc.owner_id, series_id=series.id)


async def test_resume_requires_eligibility_resolved_first(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    series = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    await svc.pause(user_id=loc.owner_id, series_id=series.id)
    await db_session.execute(update(GmbLocation).where(GmbLocation.id == loc.location_id).values(enabled=False))
    with pytest.raises(ConflictException):
        await svc.resume(user_id=loc.owner_id, series_id=series.id)
    await db_session.execute(update(GmbLocation).where(GmbLocation.id == loc.location_id).values(enabled=True))
    resumed = await svc.resume(user_id=loc.owner_id, series_id=series.id)
    assert resumed.status == "ACTIVE" and resumed.paused_reason is None


async def test_resume_respects_the_active_cap(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    a = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    await svc.pause(user_id=loc.owner_id, series_id=a.id)
    await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(local_time="10:00"))
    await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(local_time="11:00"))
    await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data(local_time="12:00"))
    with pytest.raises(ConflictException):
        await svc.resume(user_id=loc.owner_id, series_id=a.id)


async def test_resume_no_backfill_only_future_cancelled_slots_revive(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    series = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    future = await insert_occurrence(db_session, series, TODAY + timedelta(days=5))
    await svc.pause(user_id=loc.owner_id, series_id=series.id)
    fresh_future = await _reload(db_session, GmbPostSeriesOccurrence, future.id)
    assert fresh_future.status == "CANCELLED"
    # simulate this one having become "in the past" while paused
    await db_session.execute(update(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.id == future.id).values(scheduled_for=datetime.now(timezone.utc) - timedelta(hours=1)))
    await svc.resume(user_id=loc.owner_id, series_id=series.id)
    still = await _reload(db_session, GmbPostSeriesOccurrence, future.id)
    assert still.status == "CANCELLED"  # never backfilled


async def test_resuming_an_already_active_series_is_a_no_op(db_session):
    """Resume is idempotent when the series is already ACTIVE (symmetric with
    pause()/cancel() both being idempotent in their own already-final state)."""
    loc = await _loc(db_session)
    svc = await graph(db_session)
    series = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    again = await svc.resume(user_id=loc.owner_id, series_id=series.id)
    assert again.status == "ACTIVE" and again.id == series.id


async def test_completed_or_cancelled_series_cannot_resume(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    series = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    await svc.cancel(user_id=loc.owner_id, series_id=series.id)
    with pytest.raises(ConflictException):
        await svc.resume(user_id=loc.owner_id, series_id=series.id)


# ------------------------------------------------------------------------- cancel
async def test_cancel_is_idempotent_and_terminal(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    series = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    a = await svc.cancel(user_id=loc.owner_id, series_id=series.id)
    b = await svc.cancel(user_id=loc.owner_id, series_id=series.id)
    assert a.status == b.status == "CANCELLED" and a.cancelled_at is not None
    with pytest.raises(ConflictException):
        await svc.resume(user_id=loc.owner_id, series_id=series.id)


async def test_cancel_from_paused_also_works(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    series = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    await svc.pause(user_id=loc.owner_id, series_id=series.id)
    row = await svc.cancel(user_id=loc.owner_id, series_id=series.id)
    assert row.status == "CANCELLED"


async def test_completed_series_cannot_be_cancelled(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    series = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    from app.repositories.gmb_post_series_repository import GmbPostSeriesRepository

    await GmbPostSeriesRepository(db_session).cas_series_status(series.id, from_statuses=("ACTIVE",), values={"status": "COMPLETED"})
    await db_session.commit()
    with pytest.raises(ConflictException):
        await svc.cancel(user_id=loc.owner_id, series_id=series.id)


async def test_cancel_never_touches_publishing_or_history(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    series = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    publishing = await insert_occurrence(db_session, series, TODAY + timedelta(days=1), status="PUBLISHING")
    published = await insert_occurrence(db_session, series, TODAY, status="PUBLISHED")
    await svc.cancel(user_id=loc.owner_id, series_id=series.id)
    assert (await _reload(db_session, GmbPostSeriesOccurrence, publishing.id)).status == "PUBLISHING"
    assert (await _reload(db_session, GmbPostSeriesOccurrence, published.id)).status == "PUBLISHED"


# --------------------------------------------------------------------------- skip
@pytest.mark.parametrize("status", ["PENDING_GENERATION", "GENERATING", "AWAITING_APPROVAL", "SCHEDULED"])
async def test_skip_allowed_states(db_session, status):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    series = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=3), status=status)
    row = await svc.skip(user_id=loc.owner_id, series_id=series.id, occurrence_id=occ.id)
    assert row.status == "SKIPPED"


async def test_skip_is_idempotent(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    series = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=3))
    await svc.skip(user_id=loc.owner_id, series_id=series.id, occurrence_id=occ.id)
    again = await svc.skip(user_id=loc.owner_id, series_id=series.id, occurrence_id=occ.id)
    assert again.status == "SKIPPED"


@pytest.mark.parametrize("status", ["PUBLISHING", "PUBLISHED"])
async def test_skip_publishing_or_published_is_409(db_session, status):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    series = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=1), status=status)
    with pytest.raises(ConflictException):
        await svc.skip(user_id=loc.owner_id, series_id=series.id, occurrence_id=occ.id)


async def test_skipped_slot_key_stays_occupied_never_recreated(db_session):
    loc = await _loc(db_session)
    svc = await graph(db_session)
    series = await svc.create(user_id=loc.owner_id, location_id=loc.location_id, data=_create_data())
    occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=3))
    await svc.skip(user_id=loc.owner_id, series_id=series.id, occurrence_id=occ.id)
    from app.repositories.gmb_post_series_repository import GmbPostSeriesRepository

    created = await GmbPostSeriesRepository(db_session).insert_slots([
        dict(id=uuid.uuid4(), series_id=series.id, gmb_location_id=series.gmb_location_id, occurrence_date=occ.occurrence_date,
             scheduled_local="09:00", scheduled_for=occ.scheduled_for, time_zone="UTC", dst_adjusted=False,
             status="PENDING_GENERATION", pattern_version=1, generation_attempts=0)
    ])
    assert created == 0  # the unique (series_id, occurrence_date) index refused it
