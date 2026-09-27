"""GMB-10G <-> 10E/10F integration: proves a recurring occurrence's draft reaches
Google through the EXISTING, UNCHANGED 10E publish path once approved and
scheduled — text-only, with an image (same source URL as 10E), the 10E-FIX-1
media-specific 400/422 fallback, generic 400/422, 401/403/404/429, timeout, 5xx,
and PUBLISH_UNKNOWN. This module contains no publishing logic of its own; it only
drives: occurrence -> generate -> approve -> schedule_occurrence (10F) -> the 10F
schedule worker's `run_due` (10E)."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_schedule import GmbPostSchedule
from app.models.gmb_post_series import GmbPostSeriesOccurrence
from app.services.gmb_post_publishing_service import GmbPostPublishingService
from app.services.google_client import (
    GoogleAuthExpiredError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
)
from sendlo_shared.exceptions import ExternalServiceException
from tests.fake_google_client import FakeGoogleBusinessProfileClient, invalid_request
from tests.image_test_utils import make_store
from tests.schedule_test_utils import BODY, JPEG, make_due
from tests.series_test_utils import DistinctTextGenerator, graph, insert_occurrence, insert_series, seed_location, series_settings

pytestmark = pytest.mark.asyncio

TODAY = date.today()


async def _reload(session, model, row_id):
    stmt = select(model).where(model.id == row_id).execution_options(populate_existing=True)
    return await session.scalar(stmt)


async def _ready(db, *, client=None, with_image=False):
    """A series occurrence taken all the way to SCHEDULED via the real 10G
    pipeline (generate -> approve -> schedule_occurrence), ready for the 10F
    worker to claim and publish it."""
    from app.workers.post_schedule_worker import build_schedule_service

    client = client or FakeGoogleBusinessProfileClient()
    store, fake = make_store(series_settings())
    loc = await seed_location(db)
    series = await insert_series(db, loc, start_date=TODAY + timedelta(days=1))
    occ = await insert_occurrence(db, series, TODAY + timedelta(days=1))
    svc = await graph(db, generator=DistinctTextGenerator(), store=store)
    await db.commit()

    await svc.run_generation(occ.id)
    fresh = await _reload(db, GmbPostSeriesOccurrence, occ.id)
    post = await db.get(GmbPostGenerationAttempt, fresh.post_id)

    if with_image:
        key = store.key_for(post.id)
        await store.upload_thumbnail(key=key, data=JPEG)
        post.image_status = "SUCCEEDED"
        post.image_object_key = key
        post.image_content_type = "image/jpeg"
        post.image_width, post.image_height, post.image_size_bytes = 1200, 800, len(JPEG)
        await db.flush()

    pub = GmbPostPublishingService(
        db=db, settings=series_settings(), redis_client=svc._schedule_service._redis, location_repo=svc._locations,
        context_repo=svc._contexts, account_repo=svc._accounts, attempt_repo=svc._attempts,
        oauth_service=None, google_client=None, schedule_repo=svc._schedule_repo,
    )
    await pub.approve(user_id=loc.owner_id, post_id=post.id)

    outcome = await svc.schedule_occurrence(occ.id)
    assert outcome == "scheduled"
    scheduled = await _reload(db, GmbPostSeriesOccurrence, occ.id)

    worker_svc = build_schedule_service(db, series_settings(), google=client, store=store)
    await make_due(db, scheduled.schedule_id)
    return loc, series, scheduled, worker_svc, client, store, fake


async def _run_due(worker_svc, schedule_id):
    return await worker_svc.run_due(schedule_id)


def _sent(client):
    return client.create_local_post_call_log[-1][1]


async def _mirror(db, series_svc, occ_id):
    """Runs the same status-mirroring the worker's pass 1 performs."""
    await series_svc.mirror_schedules(limit=10)
    return await _reload(db, GmbPostSeriesOccurrence, occ_id)


# ------------------------------------------------------------------------- happy
async def test_text_only_occurrence_publishes_through_10e(db_session):
    loc, series, scheduled, worker_svc, client, store, fake = await _ready(db_session)
    outcome = await _run_due(worker_svc, scheduled.schedule_id)
    assert outcome == "published"
    payload = _sent(client)
    assert payload["summary"].startswith(BODY) and "media" not in payload
    assert "scheduledTime" not in payload  # 10G never sends Google-native scheduling either


async def test_occurrence_with_image_uses_the_same_10e_media_source_url(db_session):
    loc, series, scheduled, worker_svc, client, store, fake = await _ready(db_session, with_image=True)
    await _run_due(worker_svc, scheduled.schedule_id)
    payload = _sent(client)
    post_id = scheduled.post_id
    assert payload["media"] == [{"mediaFormat": "PHOTO", "sourceUrl": store.public_url(store.key_for(post_id))}]


async def test_media_specific_400_falls_back_to_text_only(db_session):
    client = FakeGoogleBusinessProfileClient()
    loc, series, scheduled, worker_svc, client, store, fake = await _ready(db_session, client=client, with_image=True)
    loc_resource = (await worker_svc._locations.get_by_id(loc.location_id)).google_location_resource
    client.create_local_post_queue[loc_resource] = [invalid_request(status=400, fields=("media[0].source_url",))]
    outcome = await _run_due(worker_svc, scheduled.schedule_id)
    assert outcome == "published"
    assert client.create_local_post_calls == 2
    assert "media" in client.create_local_post_call_log[0][1] and "media" not in client.create_local_post_call_log[1][1]


async def test_generic_400_422_never_drops_media(db_session):
    client = FakeGoogleBusinessProfileClient()
    loc, series, scheduled, worker_svc, client, store, fake = await _ready(db_session, client=client, with_image=True)
    loc_resource = (await worker_svc._locations.get_by_id(loc.location_id)).google_location_resource
    client.create_local_post_queue[loc_resource] = [invalid_request(status=422, fields=("summary",))]
    outcome = await _run_due(worker_svc, scheduled.schedule_id)
    assert outcome == "failed" and client.create_local_post_calls == 1
    assert "media" in client.create_local_post_call_log[0][1]


@pytest.mark.parametrize("error", [GooglePermissionDeniedError("403"), GoogleResourceNotFoundError("404"), GoogleRateLimitedError("429")])
async def test_403_404_429_are_definitive_failures(db_session, error):
    client = FakeGoogleBusinessProfileClient()
    loc, series, scheduled, worker_svc, client, store, fake = await _ready(db_session, client=client)
    loc_resource = (await worker_svc._locations.get_by_id(loc.location_id)).google_location_resource
    client.create_local_post_queue[loc_resource] = [error]
    outcome = await _run_due(worker_svc, scheduled.schedule_id)
    assert outcome == "failed"


async def test_401_forces_one_refresh_then_publishes(db_session):
    client = FakeGoogleBusinessProfileClient()
    loc, series, scheduled, worker_svc, client, store, fake = await _ready(db_session, client=client)
    loc_resource = (await worker_svc._locations.get_by_id(loc.location_id)).google_location_resource
    client.create_local_post_queue[loc_resource] = [GoogleAuthExpiredError("401")]
    outcome = await _run_due(worker_svc, scheduled.schedule_id)
    assert outcome == "published" and client.create_local_post_calls == 2


@pytest.mark.parametrize(
    "error",
    [ExternalServiceException("Google localPosts.create failed: timed out"), ExternalServiceException("Google API request failed (status=503): unavailable")],
)
async def test_timeout_and_5xx_are_unknown(db_session, error):
    client = FakeGoogleBusinessProfileClient()
    loc, series, scheduled, worker_svc, client, store, fake = await _ready(db_session, client=client)
    loc_resource = (await worker_svc._locations.get_by_id(loc.location_id)).google_location_resource
    client.create_local_post_queue[loc_resource] = [error]
    outcome = await _run_due(worker_svc, scheduled.schedule_id)
    assert outcome == "unknown"


async def test_no_duplicate_google_create_on_a_second_run_due(db_session):
    loc, series, scheduled, worker_svc, client, store, fake = await _ready(db_session)
    await _run_due(worker_svc, scheduled.schedule_id)
    assert await _run_due(worker_svc, scheduled.schedule_id) == "claim_lost"
    assert client.create_local_post_calls == 1


# ------------------------------------------------------------------- mirroring
async def test_series_worker_mirrors_the_published_outcome_onto_the_occurrence(db_session):
    loc, series, scheduled, worker_svc, client, store, fake = await _ready(db_session, with_image=True)
    await _run_due(worker_svc, scheduled.schedule_id)
    series_svc = await graph(db_session, store=store)
    fresh = await _mirror(db_session, series_svc, scheduled.id)
    assert fresh.status == "PUBLISHED"


async def test_series_worker_mirrors_unknown_and_never_retries(db_session):
    client = FakeGoogleBusinessProfileClient()
    loc, series, scheduled, worker_svc, client, store, fake = await _ready(db_session, client=client)
    loc_resource = (await worker_svc._locations.get_by_id(loc.location_id)).google_location_resource
    client.create_local_post_queue[loc_resource] = [ExternalServiceException("Google localPosts.create failed: timed out")]
    await _run_due(worker_svc, scheduled.schedule_id)
    series_svc = await graph(db_session, store=store)
    fresh = await _mirror(db_session, series_svc, scheduled.id)
    assert fresh.status == "UNKNOWN"
    series_fresh = await _reload(db_session, type(series), series.id)
    assert series_fresh.consecutive_failures == 1
