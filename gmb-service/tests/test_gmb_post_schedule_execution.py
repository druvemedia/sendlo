"""GMB-10F fire-time behaviour (`GmbPostScheduleService.run_due` /
`recover_stale` / `mark_overdue`) against the real schema via `db_session`,
delegating to the EXISTING 10E publish path with the fake Google client. The
scheduler never re-implements publishing: these tests assert the 10E behaviour
(media, fallback, PUBLISH_FAILED/UNKNOWN, verification) shows through it."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, select, update

from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_schedule import GmbPostSchedule
from app.repositories.gmb_post_schedule_repository import GmbPostScheduleRepository
from app.services.google_client import (
    GoogleAuthExpiredError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
)
from sendlo_shared.exceptions import ExternalServiceException
from tests.fake_google_client import FakeGoogleBusinessProfileClient, invalid_request
from tests.image_test_utils import make_store
from tests.schedule_test_utils import BODY, JPEG, graph, insert_schedule, schedule_settings, seed_post

pytestmark = pytest.mark.asyncio


async def _due(db, *, with_image=False, expected_image=None, client=None, minutes_ago=1, **seed):
    """Seeded post + a DUE schedule + the worker's service graph."""
    client = client or FakeGoogleBusinessProfileClient()
    store, fake = make_store(schedule_settings())
    s = await seed_post(db, store=store, with_image=with_image, **seed)
    expects = with_image if expected_image is None else expected_image
    row = await insert_schedule(
        db, s, minutes_ago=minutes_ago, expects_image=expects, image_object_key=store.key_for(s.post_id) if expects else None
    )
    return s, row, graph(db, client=client, store=store), client, store, fake


async def _sched(db, schedule_id):
    return await GmbPostScheduleRepository(db).get_by_id(schedule_id)


async def _post(db, post_id):
    return await db.scalar(
        select(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == post_id).execution_options(populate_existing=True)
    )


def _queue(client, s, *errors):
    client.create_local_post_queue[s.location_resource] = list(errors)


# ------------------------------------------------------------------ happy paths
async def test_scheduled_text_only_post_publishes_through_the_existing_path(db_session):
    s, row, svc, client, _store, _fake = await _due(db_session)
    assert await svc.run_due(row.id) == "published"
    sched, post = await _sched(db_session, row.id), await _post(db_session, s.post_id)
    assert sched.status == "PUBLISHED" and sched.published_at is not None and sched.claim_token is None
    assert post.workflow_status == "PUBLISHED" and post.google_media_status == "TEXT_ONLY_NO_IMAGE"
    assert client.create_local_post_calls == 1
    payload = client.create_local_post_call_log[0][1]
    assert payload["summary"] == BODY and "media" not in payload and "scheduledTime" not in payload


async def test_scheduled_post_with_image_uses_the_same_10e_media_source_url(db_session):
    s, row, svc, client, store, fake = await _due(db_session, with_image=True)
    assert await svc.run_due(row.id) == "published"
    payload = client.create_local_post_call_log[0][1]
    assert payload["media"] == [{"mediaFormat": "PHOTO", "sourceUrl": store.public_url(store.key_for(s.post_id))}]
    assert (await _post(db_session, s.post_id)).google_media_status == "ATTACHED"
    assert fake.uploads == 1 and fake.deleted == []  # only the seed upload: nothing regenerated or deleted


async def test_media_specific_400_uses_the_existing_text_only_fallback(db_session):
    s, row, svc, client, *_ = await _due(db_session, with_image=True)
    _queue(client, s, invalid_request(fields=("media[0].source_url",)))
    assert await svc.run_due(row.id) == "published"
    assert client.create_local_post_calls == 2
    assert "media" in client.create_local_post_call_log[0][1] and "media" not in client.create_local_post_call_log[1][1]
    assert (await _post(db_session, s.post_id)).google_media_status == "TEXT_ONLY_MEDIA_REJECTED"
    assert (await _sched(db_session, row.id)).status == "PUBLISHED"


@pytest.mark.parametrize("status", [400, 422])
async def test_non_media_400_422_never_silently_drops_the_image(db_session, status):
    s, row, svc, client, _store, fake = await _due(db_session, with_image=True)
    _queue(client, s, invalid_request(status=status, fields=("summary",)))
    assert await svc.run_due(row.id) == "failed"
    assert client.create_local_post_calls == 1 and "media" in client.create_local_post_call_log[0][1]
    sched = await _sched(db_session, row.id)
    assert sched.status == "FAILED" and sched.failure_reason == "PUBLISH_FAILED"
    assert (await _post(db_session, s.post_id)).image_status == "SUCCEEDED" and fake.deleted == []


async def test_401_forces_one_refresh_then_publishes(db_session):
    s, row, svc, client, *_ = await _due(db_session)
    _queue(client, s, GoogleAuthExpiredError("401"))
    assert await svc.run_due(row.id) == "published" and client.create_local_post_calls == 2


@pytest.mark.parametrize("error", [GooglePermissionDeniedError("403"), GoogleResourceNotFoundError("404"), GoogleRateLimitedError("429")])
async def test_403_404_429_fail_definitively_with_no_automatic_retry(db_session, error):
    s, row, svc, client, store, _fake = await _due(db_session, with_image=True)
    _queue(client, s, error)
    assert await svc.run_due(row.id) == "failed"
    sched, post = await _sched(db_session, row.id), await _post(db_session, s.post_id)
    assert sched.status == "FAILED" and sched.failure_reason == "PUBLISH_FAILED" and post.workflow_status == "PUBLISH_FAILED"
    assert await svc.run_due(row.id) == "claim_lost"  # a FAILED schedule is never auto-retried
    assert client.create_local_post_calls == 1
    # the owner's explicit retry (publish-now) re-sends the SAME media URL
    retried = await svc._publishing.publish(user_id=s.owner_id, post_id=s.post_id)
    assert retried.workflow_status == "PUBLISHED"
    assert client.create_local_post_call_log[0][1]["media"] == client.create_local_post_call_log[1][1]["media"]


@pytest.mark.parametrize(
    "error",
    [
        ExternalServiceException("Google localPosts.create failed: timed out"),
        ExternalServiceException("Google API request failed (status=503): unavailable"),
    ],
)
async def test_timeout_and_5xx_are_unknown_and_never_retried(db_session, error):
    s, row, svc, client, *_ = await _due(db_session, with_image=True)
    _queue(client, s, error)
    assert await svc.run_due(row.id) == "unknown"
    sched, post = await _sched(db_session, row.id), await _post(db_session, s.post_id)
    assert sched.status == "UNKNOWN" and sched.failure_reason == "PUBLISH_OUTCOME_UNKNOWN"
    assert post.workflow_status == "PUBLISH_UNKNOWN"
    assert client.create_local_post_calls == 1 and "media" in client.create_local_post_call_log[0][1]  # media not dropped
    assert await svc.run_due(row.id) == "claim_lost" and client.create_local_post_calls == 1


async def test_existing_google_verification_still_applies(db_session):
    s, row, svc, client, *_ = await _due(db_session)
    _queue(client, s, {"name": f"{s.location_resource}/localPosts/p1", "summary": "DIFFERENT", "state": "LIVE"})
    assert await svc.run_due(row.id) == "failed"
    assert (await _post(db_session, s.post_id)).workflow_status == "PUBLISH_FAILED"


async def test_running_twice_never_creates_two_google_posts(db_session):
    s, row, svc, client, *_ = await _due(db_session)
    assert await svc.run_due(row.id) == "published"
    assert await svc.run_due(row.id) == "claim_lost"
    assert client.create_local_post_calls == 1


# ----------------------------------------------------------- timing / overdue
async def test_future_schedule_is_not_claimed(db_session):
    s, row, svc, client, *_ = await _due(db_session, minutes_ago=-30)
    assert await svc.run_due(row.id) == "claim_lost"
    assert (await _sched(db_session, row.id)).status == "SCHEDULED" and client.create_local_post_calls == 0


async def test_within_the_grace_window_still_publishes(db_session):
    s, row, svc, client, *_ = await _due(db_session, minutes_ago=14)
    assert await svc.run_due(row.id) == "published"


async def test_overdue_beyond_grace_becomes_missed_and_is_never_published_late(db_session):
    s, row, svc, client, *_ = await _due(db_session, minutes_ago=20)
    assert await svc.run_due(row.id) == "claim_lost"  # the claim itself refuses an overdue row
    assert await svc.mark_overdue() == 1
    sched = await _sched(db_session, row.id)
    assert sched.status == "MISSED" and sched.failure_reason == "OVERDUE" and "not published late" in sched.failure_message
    assert client.create_local_post_calls == 0
    assert (await _post(db_session, s.post_id)).workflow_status == "APPROVED"  # owner may publish now / reschedule
    assert await svc.mark_overdue() == 0  # idempotent


async def test_due_time_comparisons_use_the_database_clock(db_session):
    s, row, svc, *_ = await _due(db_session)
    seen: list[tuple[str, object]] = []

    def _spy(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        seen.append((statement, parameters))

    sync_conn = (await db_session.connection()).sync_connection
    event.listen(sync_conn, "before_cursor_execute", _spy)
    try:
        repo = GmbPostScheduleRepository(db_session)
        await repo.list_due(batch_size=5, per_location_max=2)
        await repo.claim(row.id, grace=timedelta(minutes=15))
        await repo.mark_overdue(grace=timedelta(minutes=15), message="x")
    finally:
        event.remove(sync_conn, "before_cursor_execute", _spy)
    assert sum("now()" in stmt.lower() for stmt, _ in seen) >= 3  # due scan, claim, overdue sweep: the DB clock
    for _stmt, parameters in seen:
        values = parameters.values() if isinstance(parameters, dict) else parameters
        assert not any(isinstance(v, datetime) for v in values)  # never a Python-host timestamp


# ------------------------------------------------------------ fire-time preconditions
async def test_location_disabled_at_fire_time_fails_without_calling_google(db_session):
    s, row, svc, client, *_ = await _due(db_session)
    await db_session.execute(update(GmbLocation).where(GmbLocation.id == s.location_id).values(enabled=False))
    assert await svc.run_due(row.id) == "failed"
    assert (await _sched(db_session, row.id)).failure_reason == "LOCATION_DISABLED" and client.create_local_post_calls == 0


async def test_account_disconnected_at_fire_time_fails(db_session):
    s, row, svc, client, *_ = await _due(db_session)
    await db_session.execute(update(GmbAccount).where(GmbAccount.id == s.account_id).values(connected=False))
    assert await svc.run_due(row.id) == "failed"
    assert (await _sched(db_session, row.id)).failure_reason == "ACCOUNT_DISCONNECTED" and client.create_local_post_calls == 0


async def test_location_content_expired_at_fire_time_fails_with_a_clear_reason(db_session):
    s, row, svc, client, *_ = await _due(db_session)
    await db_session.execute(update(GmbLocation).where(GmbLocation.id == s.location_id).values(google_location_resource=None))
    assert await svc.run_due(row.id) == "failed"
    sched = await _sched(db_session, row.id)
    assert sched.status == "FAILED" and sched.failure_reason == "LOCATION_CONTENT_EXPIRED" and "discovery" in sched.failure_message
    assert client.create_local_post_calls == 0  # and no silent rediscovery happens at fire time


async def test_expiry_passing_between_schedule_and_fire_is_caught_by_the_retention_clear(db_session):
    s, row, svc, client, *_ = await _due(db_session)
    await db_session.execute(update(GmbLocation).where(GmbLocation.id == s.location_id).values(google_content_expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)))
    assert await svc.run_due(row.id) == "failed"
    assert (await _sched(db_session, row.id)).failure_reason == "LOCATION_CONTENT_EXPIRED" and client.create_local_post_calls == 0


@pytest.mark.parametrize("status", ["EDITED", "GENERATED", "PUBLISH_FAILED"])
async def test_post_no_longer_approved_at_fire_time_fails(db_session, status):
    s, row, svc, client, *_ = await _due(db_session)
    await db_session.execute(update(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == s.post_id).values(workflow_status=status))
    assert await svc.run_due(row.id) == "failed"
    assert (await _sched(db_session, row.id)).failure_reason == "POST_NOT_APPROVED" and client.create_local_post_calls == 0


async def test_post_already_publish_unknown_marks_the_schedule_unknown_without_a_call(db_session):
    s, row, svc, client, *_ = await _due(db_session)
    await db_session.execute(update(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == s.post_id).values(workflow_status="PUBLISH_UNKNOWN"))
    assert await svc.run_due(row.id) == "unknown"
    assert (await _sched(db_session, row.id)).status == "UNKNOWN" and client.create_local_post_calls == 0


async def test_post_already_published_never_publishes_again(db_session):
    s, row, svc, client, *_ = await _due(db_session)
    await db_session.execute(update(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == s.post_id).values(workflow_status="PUBLISHED", published_at=datetime.now(timezone.utc)))
    assert await svc.run_due(row.id) == "cancelled"
    sched = await _sched(db_session, row.id)
    assert sched.status == "CANCELLED" and sched.failure_reason == "POST_ALREADY_PUBLISHED" and client.create_local_post_calls == 0


async def test_offer_post_is_never_published_by_the_scheduler(db_session):
    from app.models.enums import GmbPostType

    s, row, svc, client, *_ = await _due(db_session)
    await db_session.execute(update(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == s.post_id).values(post_type=GmbPostType.OFFER))
    assert await svc.run_due(row.id) == "failed"
    assert (await _sched(db_session, row.id)).failure_reason == "POST_TYPE_UNSUPPORTED" and client.create_local_post_calls == 0


async def test_schedule_that_no_longer_matches_its_post_location_fails(db_session):
    s, row, svc, client, *_ = await _due(db_session)
    other = await seed_post(db_session)
    await db_session.execute(update(GmbPostSchedule).where(GmbPostSchedule.id == row.id).values(gmb_location_id=other.location_id))
    assert await svc.run_due(row.id) == "failed"
    assert (await _sched(db_session, row.id)).failure_reason == "SCHEDULE_INTEGRITY" and client.create_local_post_calls == 0


# ----------------------------------------------------------- image at fire time
async def test_expected_image_missing_at_fire_time_fails_and_never_publishes_text_only(db_session):
    s, row, svc, client, store, fake = await _due(db_session, with_image=True)
    fake.objects.pop(store.key_for(s.post_id))
    assert await svc.run_due(row.id) == "failed"
    sched = await _sched(db_session, row.id)
    assert sched.status == "FAILED" and sched.failure_reason == "IMAGE_UNAVAILABLE" and client.create_local_post_calls == 0
    assert fake.uploads == 1 and fake.deleted == []  # nothing regenerated / deleted
    assert (await _post(db_session, s.post_id)).workflow_status == "APPROVED"


@pytest.mark.parametrize("image_status", ["EXPIRED", "FAILED", "PENDING", None])
async def test_expected_image_no_longer_succeeded_fails(db_session, image_status):
    s, row, svc, client, *_ = await _due(db_session, with_image=True)
    await db_session.execute(update(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == s.post_id).values(image_status=image_status))
    assert await svc.run_due(row.id) == "failed"
    assert (await _sched(db_session, row.id)).failure_reason == "IMAGE_UNAVAILABLE" and client.create_local_post_calls == 0


async def test_image_key_changed_since_scheduling_fails(db_session):
    s, row, svc, client, store, fake = await _due(db_session, with_image=True)
    other = store.key_for(uuid.uuid4())
    fake.objects[other], fake.content_types[other] = JPEG, "image/jpeg"
    await db_session.execute(update(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == s.post_id).values(image_object_key=other))
    assert await svc.run_due(row.id) == "failed"
    assert (await _sched(db_session, row.id)).failure_reason == "IMAGE_UNAVAILABLE" and client.create_local_post_calls == 0


async def test_image_object_with_wrong_content_type_or_size_fails(db_session):
    s, row, svc, client, store, fake = await _due(db_session, with_image=True)
    key = store.key_for(s.post_id)
    fake.content_types[key] = "image/png"
    assert await svc.run_due(row.id) == "failed" and client.create_local_post_calls == 0

    s2, row2, svc2, client2, store2, fake2 = await _due(db_session, with_image=True)
    fake2.objects[store2.key_for(s2.post_id)] = JPEG + b"tampered"  # size no longer matches the recorded thumbnail
    assert await svc2.run_due(row2.id) == "failed"
    assert (await _sched(db_session, row2.id)).failure_reason == "IMAGE_UNAVAILABLE" and client2.create_local_post_calls == 0


async def test_schedule_without_an_expected_image_remains_text_only(db_session):
    s, row, svc, client, *_ = await _due(db_session, with_image=False)
    assert await svc.run_due(row.id) == "published" and "media" not in client.create_local_post_call_log[0][1]


# ------------------------------------------------------------ stale-claim recovery
async def _stale(db, *, attempt_count=1, ttl_minutes=20, **seed):
    client = FakeGoogleBusinessProfileClient()
    store, fake = make_store(schedule_settings())
    s = await seed_post(db, store=store, **seed)
    token = uuid.uuid4()
    row = await insert_schedule(
        db, s, status="PUBLISHING", claim_token=token, attempt_count=attempt_count,
        claimed_at=datetime.now(timezone.utc) - timedelta(minutes=ttl_minutes),
    )
    return s, row, token, graph(db, client=client, store=store), client


async def test_fresh_claim_is_not_stale(db_session):
    s, row, token, svc, client = await _stale(db_session, ttl_minutes=1)
    assert await svc.recover_stale(row.id, token) == "not_stale"
    assert (await _sched(db_session, row.id)).status == "PUBLISHING"


async def test_crash_before_google_create_requeues_within_the_attempt_bound(db_session):
    s, row, token, svc, client = await _stale(db_session, attempt_count=1)
    assert await svc.recover_stale(row.id, token) == "requeued"
    sched = await _sched(db_session, row.id)
    assert sched.status == "SCHEDULED" and sched.claim_token is None and client.create_local_post_calls == 0


async def test_requeue_is_bounded_then_fails(db_session):
    s, row, token, svc, client = await _stale(db_session, attempt_count=3)
    assert await svc.recover_stale(row.id, token) == "failed"
    sched = await _sched(db_session, row.id)
    assert sched.status == "FAILED" and sched.failure_reason == "CLAIM_ABANDONED" and client.create_local_post_calls == 0


async def test_crash_after_google_create_started_is_unknown_never_a_second_create(db_session):
    s, row, token, svc, client = await _stale(db_session)
    await db_session.execute(update(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == s.post_id).values(google_create_started_at=datetime.now(timezone.utc)))
    assert await svc.recover_stale(row.id, token) == "unknown"
    assert (await _sched(db_session, row.id)).status == "UNKNOWN"
    assert (await _post(db_session, s.post_id)).workflow_status == "PUBLISH_UNKNOWN"
    assert client.create_local_post_calls == 0


async def test_existing_resource_id_is_reconciled_by_get_never_created_again(db_session):
    s, row, token, svc, client = await _stale(db_session)
    resource = f"{s.location_resource}/localPosts/already-there"
    await db_session.execute(update(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == s.post_id).values(google_post_resource_id=resource))

    async def _get(*, access_token, post_resource):  # noqa: ARG001
        return {"name": resource, "summary": BODY, "state": "LIVE"}

    client.get_local_post = _get
    assert await svc.recover_stale(row.id, token) == "published"
    assert client.create_local_post_calls == 0
    assert (await _sched(db_session, row.id)).status == "PUBLISHED" and (await _post(db_session, s.post_id)).workflow_status == "PUBLISHED"


@pytest.mark.parametrize(
    "post_status,expected",
    [("PUBLISHED", "PUBLISHED"), ("PUBLISH_UNKNOWN", "UNKNOWN"), ("PUBLISH_FAILED", "FAILED")],
)
async def test_recovery_mirrors_an_outcome_already_recorded_on_the_post(db_session, post_status, expected):
    s, row, token, svc, client = await _stale(db_session)
    await db_session.execute(
        update(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == s.post_id)
        .values(workflow_status=post_status, published_at=datetime.now(timezone.utc), publish_error="earlier failure")
    )
    await svc.recover_stale(row.id, token)
    assert (await _sched(db_session, row.id)).status == expected and client.create_local_post_calls == 0


async def test_only_one_recovering_worker_takes_over_a_stale_claim(db_session):
    s, row, token, svc, _client = await _stale(db_session)
    repo = GmbPostScheduleRepository(db_session)
    first = await repo.takeover_stale(row.id, old_token=token, ttl=timedelta(minutes=10))
    second = await repo.takeover_stale(row.id, old_token=token, ttl=timedelta(minutes=10))
    assert first is not None and first.claim_token != token and second is None


async def test_a_lost_claim_cannot_finalize(db_session):
    """The old token is invalid after a takeover: a zombie worker's late result
    is discarded, not applied."""
    s, row, token, svc, _client = await _stale(db_session)
    repo = GmbPostScheduleRepository(db_session)
    stale_copy = await repo.get_by_id(row.id)
    old_token, old_version = stale_copy.claim_token, stale_copy.version
    await repo.takeover_stale(row.id, old_token=token, ttl=timedelta(minutes=10))
    zombie = GmbPostSchedule(id=row.id, claim_token=old_token, version=old_version)
    assert await repo.finalize(zombie, status="PUBLISHED") is False
    assert (await _sched(db_session, row.id)).status == "PUBLISHING"
