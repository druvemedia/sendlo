"""GMB-10G retention / resource-expiry interaction: materialization bounded by
location Content expiry, auto-pause on an ineligible location, resume after
discovery is re-run, images generated within ~7 days staying inside the 90-day
window, an image becoming unavailable before fire time, and long-running series
never extending retention."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from app.models.gmb_location import GmbLocation
from app.models.gmb_post_series import GmbPostSeries, GmbPostSeriesOccurrence
from app.repositories.gmb_post_series_repository import GmbPostSeriesRepository
from app.services.gmb_post_publishing_service import GmbPostPublishingService
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.image_test_utils import make_store
from tests.schedule_test_utils import JPEG, make_due
from tests.series_test_utils import DistinctTextGenerator, graph, insert_occurrence, insert_series, seed_location, series_settings

pytestmark = pytest.mark.asyncio

TODAY = date.today()


async def _reload(session, model, row_id):
    stmt = select(model).where(model.id == row_id).execution_options(populate_existing=True)
    return await session.scalar(stmt)


# --------------------------------------------------------------- location expiry
async def test_materialization_never_creates_slots_beyond_location_content_expiry(db_session):
    loc = await seed_location(db_session, location_expires_in=timedelta(hours=20))
    series = await insert_series(db_session, loc, start_date=TODAY, )
    svc = await graph(db_session, generator=DistinctTextGenerator())
    await svc.materialize_series(series.id)
    rows = list(await db_session.scalars(select(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.series_id == series.id)))
    cutoff = datetime.now(timezone.utc) + timedelta(hours=19)  # location expiry (20h) minus the 1h margin
    assert all(r.scheduled_for < cutoff for r in rows)


async def test_already_expired_location_content_pauses_the_series(db_session):
    loc = await seed_location(db_session, location_expires_in=timedelta(seconds=-5))
    series = await insert_series(db_session, loc, start_date=TODAY)
    svc = await graph(db_session, generator=DistinctTextGenerator())
    created = await svc.materialize_series(series.id)
    assert created == 0
    fresh = await _reload(db_session, GmbPostSeries, series.id)
    assert fresh.status == "PAUSED" and fresh.paused_reason == "LOCATION_CONTENT_EXPIRED"


async def test_resume_after_re_running_discovery_reinstates_the_series(db_session):
    loc = await seed_location(db_session, location_expires_in=timedelta(seconds=-5))
    series = await insert_series(db_session, loc, start_date=TODAY)
    svc = await graph(db_session, generator=DistinctTextGenerator())
    await svc.materialize_series(series.id)  # auto-pauses
    fresh = await _reload(db_session, GmbPostSeries, series.id)
    assert fresh.status == "PAUSED"

    with pytest.raises(Exception):  # resume still blocked: the location is still expired
        await svc.resume(user_id=loc.owner_id, series_id=series.id)

    # the owner re-runs discovery (simulated: a fresh google_location_resource + expiry)
    await db_session.execute(
        update(GmbLocation).where(GmbLocation.id == loc.location_id).values(
            google_location_resource=f"accounts/1/locations/{loc.location_id.hex[:8]}",
            google_content_expires_at=datetime.now(timezone.utc) + timedelta(days=30),
        )
    )
    resumed = await svc.resume(user_id=loc.owner_id, series_id=series.id)
    assert resumed.status == "ACTIVE" and resumed.paused_reason is None


async def test_fire_time_location_content_expiry_fails_the_occurrence_and_pauses_the_series(db_session):
    """Expiry passing BETWEEN scheduling and fire time (not caught at creation)."""
    client = FakeGoogleBusinessProfileClient()
    store, fake = make_store(series_settings())
    loc = await seed_location(db_session)
    series = await insert_series(db_session, loc, start_date=TODAY + timedelta(days=1))
    occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=1))
    svc = await graph(db_session, generator=DistinctTextGenerator(), store=store)
    await db_session.commit()
    await svc.run_generation(occ.id)
    fresh = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    pub = GmbPostPublishingService(
        db=db_session, settings=series_settings(), redis_client=svc._schedule_service._redis, location_repo=svc._locations,
        context_repo=svc._contexts, account_repo=svc._accounts, attempt_repo=svc._attempts,
        oauth_service=None, google_client=None, schedule_repo=svc._schedule_repo,
    )
    await pub.approve(user_id=loc.owner_id, post_id=fresh.post_id)
    await svc.schedule_occurrence(occ.id)
    scheduled = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)

    # location expires between scheduling and fire time
    await db_session.execute(update(GmbLocation).where(GmbLocation.id == loc.location_id).values(google_location_resource=None))
    from app.workers.post_schedule_worker import build_schedule_service

    worker_svc = build_schedule_service(db_session, series_settings(), google=client, store=store)
    await make_due(db_session, scheduled.schedule_id)
    outcome = await worker_svc.run_due(scheduled.schedule_id)
    assert outcome == "failed" and client.create_local_post_calls == 0

    await svc.mirror_schedules(limit=10)
    mirrored = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    assert mirrored.status == "FAILED"
    series_fresh = await _reload(db_session, GmbPostSeries, series.id)
    assert series_fresh.status == "PAUSED" and series_fresh.paused_reason == "LOCATION_CONTENT_EXPIRED"


# ------------------------------------------------------------------------ images
async def test_images_generated_within_the_horizon_stay_inside_the_90_day_window(db_session):
    """An occurrence generated ~1 day before its slot is nowhere near the 90-day
    image retention boundary — the 10F pre-flight passes normally."""
    loc = await seed_location(db_session)
    store, fake = make_store(series_settings())
    series = await insert_series(db_session, loc, start_date=TODAY + timedelta(days=1))
    occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=1))
    svc = await graph(db_session, generator=DistinctTextGenerator(), store=store)
    await db_session.commit()
    await svc.run_generation(occ.id)
    fresh = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt

    post = await db_session.get(GmbPostGenerationAttempt, fresh.post_id)
    key = store.key_for(post.id)
    await store.upload_thumbnail(key=key, data=JPEG)
    post.image_status, post.image_object_key, post.image_content_type = "SUCCEEDED", key, "image/jpeg"
    post.image_width, post.image_height, post.image_size_bytes = 1200, 800, len(JPEG)
    await db_session.flush()
    pub = GmbPostPublishingService(
        db=db_session, settings=series_settings(), redis_client=svc._schedule_service._redis, location_repo=svc._locations,
        context_repo=svc._contexts, account_repo=svc._accounts, attempt_repo=svc._attempts,
        oauth_service=None, google_client=None, schedule_repo=svc._schedule_repo,
    )
    await pub.approve(user_id=loc.owner_id, post_id=post.id)
    outcome = await svc.schedule_occurrence(occ.id)
    assert outcome == "scheduled"
    scheduled = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    assert scheduled.schedule_id is not None
    from app.repositories.gmb_post_schedule_repository import GmbPostScheduleRepository

    sched = await GmbPostScheduleRepository(db_session).get_by_id(scheduled.schedule_id)
    assert sched.expects_image is True


async def test_image_unavailable_at_fire_time_fails_the_occurrence_not_text_only(db_session):
    client = FakeGoogleBusinessProfileClient()
    store, fake = make_store(series_settings())
    loc = await seed_location(db_session)
    series = await insert_series(db_session, loc, start_date=TODAY + timedelta(days=1))
    occ = await insert_occurrence(db_session, series, TODAY + timedelta(days=1))
    svc = await graph(db_session, generator=DistinctTextGenerator(), store=store)
    await db_session.commit()
    await svc.run_generation(occ.id)
    fresh = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)
    from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt

    post = await db_session.get(GmbPostGenerationAttempt, fresh.post_id)
    key = store.key_for(post.id)
    await store.upload_thumbnail(key=key, data=JPEG)
    post.image_status, post.image_object_key, post.image_content_type = "SUCCEEDED", key, "image/jpeg"
    post.image_width, post.image_height, post.image_size_bytes = 1200, 800, len(JPEG)
    await db_session.flush()
    pub = GmbPostPublishingService(
        db=db_session, settings=series_settings(), redis_client=svc._schedule_service._redis, location_repo=svc._locations,
        context_repo=svc._contexts, account_repo=svc._accounts, attempt_repo=svc._attempts,
        oauth_service=None, google_client=None, schedule_repo=svc._schedule_repo,
    )
    await pub.approve(user_id=loc.owner_id, post_id=post.id)
    await svc.schedule_occurrence(occ.id)
    scheduled = await _reload(db_session, GmbPostSeriesOccurrence, occ.id)

    fake.objects.pop(key)  # the thumbnail object disappears before fire time

    from app.workers.post_schedule_worker import build_schedule_service

    worker_svc = build_schedule_service(db_session, series_settings(), google=client, store=store)
    await make_due(db_session, scheduled.schedule_id)
    outcome = await worker_svc.run_due(scheduled.schedule_id)

    assert outcome == "failed" and client.create_local_post_calls == 0  # never silently text-only
    from app.repositories.gmb_post_schedule_repository import GmbPostScheduleRepository

    sched = await GmbPostScheduleRepository(db_session).get_by_id(scheduled.schedule_id)
    assert sched.failure_reason == "IMAGE_UNAVAILABLE"


# --------------------------------------------------------------- long-running series
async def test_long_running_series_never_extends_retention_or_pre_generates_the_whole_series(db_session):
    """An indefinite (no end condition) series materializes only within the
    rolling horizon, never the whole conceptual series."""
    loc = await seed_location(db_session, location_expires_in=timedelta(days=30))
    series = await insert_series(db_session, loc, start_date=TODAY)  # no end_date, no max_occurrences
    settings = series_settings(gmb_post_series_horizon_days=7)
    svc = await graph(db_session, generator=DistinctTextGenerator())
    svc._settings = settings
    await svc.materialize_series(series.id)
    rows = list(await db_session.scalars(select(GmbPostSeriesOccurrence.occurrence_date).where(GmbPostSeriesOccurrence.series_id == series.id)))
    assert len(rows) <= 8  # the 7-day horizon (+/-1 for same-day), never hundreds of rows
    assert max(rows) <= TODAY + timedelta(days=8)
