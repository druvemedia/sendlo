"""GMB-10F service-level tests against the real migrated `gmb` schema via the
rollback `db_session` fixture: data model, creation validation, retention
bounds, edit / publish-now / cancel / reschedule semantics, and ownership.
Google is the fake client, storage the in-memory `FakeMinio`. Real concurrency
(claim races, two workers) lives in `test_gmb_post_schedule_races.py`."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.models.business_context import GmbBusinessContext
from app.models.enums import GmbPostType
from app.models.gmb_location import GmbLocation
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_schedule import GmbPostSchedule
from app.repositories.gmb_post_schedule_repository import ActiveScheduleExists, GmbPostScheduleRepository
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.image_test_utils import make_store
from tests.schedule_test_utils import (
    JPEG,
    graph,
    insert_schedule,
    local_in,
    make_due,
    schedule_settings,
    seed_post,
)

pytestmark = pytest.mark.asyncio


async def _ctx(db, *, store=None, **seed):
    store = store or make_store(schedule_settings())[0]
    s = await seed_post(db, store=store, **seed)
    return s, graph(db, store=store), store


async def _post(db, post_id):
    return await db.scalar(
        select(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == post_id).execution_options(populate_existing=True)
    )


# ------------------------------------------------------------------ data model
async def test_create_persists_utc_instant_zone_and_local_snapshot(db_session):
    s, svc, _ = await _ctx(db_session)
    row = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(3, tz="Asia/Kolkata"), time_zone="Asia/Kolkata")
    assert row.status == "SCHEDULED" and row.version == 1 and row.attempt_count == 0
    assert row.time_zone == "Asia/Kolkata" and row.scheduled_for_local == local_in(3, tz="Asia/Kolkata")
    assert row.scheduled_for.tzinfo is not None and row.scheduled_for.utcoffset() == timedelta(0)
    assert abs((row.scheduled_for - datetime.now(timezone.utc)) - timedelta(hours=3)) < timedelta(minutes=2)
    assert (row.post_id, row.gmb_location_id, row.created_by_user_id) == (s.post_id, s.location_id, s.owner_id)
    assert row.expects_image is False and row.image_object_key is None
    assert row.claim_token is None and row.claimed_at is None and row.published_at is None and row.cancelled_at is None


async def test_foreign_keys_are_enforced(db_session):
    s, _svc, _ = await _ctx(db_session)
    with pytest.raises(IntegrityError):
        await GmbPostScheduleRepository(db_session).insert(
            post_id=uuid.uuid4(), gmb_location_id=s.location_id, created_by_user_id=s.owner_id,
            scheduled_for=datetime.now(timezone.utc), time_zone="UTC", scheduled_for_local="2026-01-01T00:00",
            expects_image=False, image_object_key=None,
        )


async def test_only_one_active_schedule_per_post_at_the_database_level(db_session):
    s, _svc, _ = await _ctx(db_session)
    await insert_schedule(db_session, s, minutes_ago=-60)
    with pytest.raises(ActiveScheduleExists):
        await insert_schedule(db_session, s, minutes_ago=-90)
    # a PUBLISHING schedule is active too
    await db_session.execute(update(GmbPostSchedule).where(GmbPostSchedule.post_id == s.post_id).values(status="PUBLISHING"))
    with pytest.raises(ActiveScheduleExists):
        await insert_schedule(db_session, s, minutes_ago=-90)


async def test_terminal_schedules_coexist_with_a_replacement(db_session):
    s, svc, _ = await _ctx(db_session)
    first = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    cancelled = await svc.cancel(user_id=s.owner_id, post_id=s.post_id)
    second = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(3), time_zone="UTC")
    assert cancelled.id == first.id and cancelled.status == "CANCELLED" and second.id != first.id
    rows = list(await db_session.scalars(select(GmbPostSchedule).where(GmbPostSchedule.post_id == s.post_id)))
    assert sorted(r.status for r in rows) == ["CANCELLED", "SCHEDULED"]


async def test_version_increments_on_every_state_change(db_session):
    s, svc, _ = await _ctx(db_session)
    row = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    assert row.version == 1
    row = await svc.reschedule(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(3), time_zone="UTC", version=1)
    assert row.version == 2
    await make_due(db_session, row.id)
    claimed = await GmbPostScheduleRepository(db_session).claim(row.id, grace=timedelta(minutes=15))
    assert claimed.version == 3 and claimed.attempt_count == 1 and claimed.claim_token is not None


async def test_context_timezone_change_never_moves_an_existing_schedule(db_session):
    s, svc, _ = await _ctx(db_session)
    db_session.add(GmbBusinessContext(gmb_location_id=s.location_id, time_zone="Asia/Kolkata"))
    await db_session.flush()
    row = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(4, tz="Asia/Kolkata"), time_zone=None)
    assert row.time_zone == "Asia/Kolkata"  # defaulted from the context, then COPIED
    before = (row.scheduled_for, row.time_zone, row.scheduled_for_local)
    await db_session.execute(update(GmbBusinessContext).where(GmbBusinessContext.gmb_location_id == s.location_id).values(time_zone="America/New_York"))
    fresh = await GmbPostScheduleRepository(db_session).get_by_id(row.id)
    assert (fresh.scheduled_for, fresh.time_zone, fresh.scheduled_for_local) == before


async def test_missing_zone_with_no_context_default_is_rejected(db_session):
    s, svc, _ = await _ctx(db_session)
    with pytest.raises(ValidationException):
        await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone=None)


# ------------------------------------------------------- creation validation
@pytest.mark.parametrize("status", ["GENERATED", "EDITED", "PUBLISH_FAILED", "PUBLISH_UNKNOWN"])
async def test_only_approved_posts_can_be_scheduled(db_session, status):
    s, svc, _ = await _ctx(db_session, workflow_status=status)
    with pytest.raises(ConflictException):
        await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")


async def test_scheduling_never_implies_approval_and_never_changes_the_post(db_session):
    s, svc, _ = await _ctx(db_session)
    await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    assert (await _post(db_session, s.post_id)).workflow_status == "APPROVED"


async def test_already_published_post_cannot_be_scheduled(db_session):
    s, svc, _ = await _ctx(db_session, workflow_status="PUBLISHED")
    with pytest.raises(ConflictException) as exc:
        await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    assert "already been published" in str(exc.value.message)


@pytest.mark.parametrize("post_type", [GmbPostType.OFFER, GmbPostType.EVENT])
async def test_only_update_posts_can_be_scheduled(db_session, post_type):
    s, svc, _ = await _ctx(db_session, post_type=post_type)
    with pytest.raises(ValidationException):
        await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")


async def test_disabled_location_and_disconnected_account_are_rejected(db_session):
    s, svc, _ = await _ctx(db_session, enabled=False)
    with pytest.raises(ConflictException):
        await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    s2, svc2, _ = await _ctx(db_session, connected=False)
    with pytest.raises(ConflictException):
        await svc2.create(user_id=s2.owner_id, post_id=s2.post_id, scheduled_for_local=local_in(2), time_zone="UTC")


async def test_invalid_timezone_is_rejected(db_session):
    s, svc, _ = await _ctx(db_session)
    for bad in ("+05:30", "IST", "Mars/Olympus"):
        with pytest.raises(ValidationException):
            await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone=bad)


@pytest.mark.parametrize("hours,ok", [(-1, False), (0, False), (0.05, False), (0.2, True), (24 * 29, True), (24 * 30 + 1, False), (24 * 45, False)])
async def test_lead_time_and_window_boundaries(db_session, hours, ok):
    s, svc, _ = await _ctx(db_session, location_expires_in=None)
    coro = svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(hours), time_zone="UTC")
    if ok:
        assert (await coro).status == "SCHEDULED"
    else:
        with pytest.raises(ValidationException):
            await coro


async def _fixed_now(svc, when):
    async def _now():
        return when
    svc._now = _now


async def test_nonexistent_dst_time_is_rejected_at_the_api_boundary(db_session):
    s, svc, _ = await _ctx(db_session, location_expires_in=None)
    await _fixed_now(svc, datetime(2026, 3, 1, tzinfo=timezone.utc))
    with pytest.raises(ValidationException) as exc:
        await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local="2026-03-08T02:30", time_zone="America/New_York")
    assert "does not exist" in str(exc.value.message)
    assert await db_session.scalar(select(GmbPostSchedule).where(GmbPostSchedule.post_id == s.post_id)) is None


async def test_ambiguous_dst_time_is_persisted_as_the_first_occurrence(db_session):
    s, svc, _ = await _ctx(db_session, location_expires_in=None)
    await _fixed_now(svc, datetime(2026, 10, 25, tzinfo=timezone.utc))
    row = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local="2026-11-01T01:30", time_zone="America/New_York")
    assert row.scheduled_for == datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)
    from app.schemas.post_schedule import GmbPostScheduleResponse

    dto = GmbPostScheduleResponse.model_validate(row)
    assert dto.utc_offset == "-04:00" and dto.scheduled_for_local == "2026-11-01T01:30"


async def test_location_resource_expired_or_null_rejects_scheduling(db_session):
    s, svc, _ = await _ctx(db_session)
    await db_session.execute(update(GmbLocation).where(GmbLocation.id == s.location_id).values(google_location_resource=None))
    await db_session.flush()
    with pytest.raises(ConflictException) as exc:
        await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    assert "discovery" in str(exc.value.message)


async def test_schedule_must_precede_location_content_expiry_minus_margin(db_session):
    s, svc, _ = await _ctx(db_session, location_expires_in=timedelta(minutes=90))
    with pytest.raises(ValidationException):  # expiry-1h = +30 min; +40 min is too late
        await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(40 / 60), time_zone="UTC")
    assert (await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(15 / 60), time_zone="UTC")).status == "SCHEDULED"


async def test_expired_location_content_is_cleared_and_rejected(db_session):
    s, svc, _ = await _ctx(db_session, location_expires_in=timedelta(seconds=-5))
    with pytest.raises(ConflictException):
        await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")


# ----------------------------------------------------------- image intent / retention
async def test_schedule_snapshots_the_expected_image(db_session):
    s, svc, store = await _ctx(db_session, with_image=True)
    row = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    assert row.expects_image is True and row.image_object_key == store.key_for(s.post_id)


async def test_post_without_an_image_stays_text_only(db_session):
    s, svc, _ = await _ctx(db_session)
    row = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    assert row.expects_image is False and row.image_object_key is None


async def test_image_that_is_not_currently_publishable_blocks_scheduling(db_session):
    s, svc, store = await _ctx(db_session, with_image=True)
    store._storage.objects.pop(store.key_for(s.post_id))  # object gone
    with pytest.raises(ValidationException):
        await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")


async def test_image_that_expires_before_the_scheduled_time_blocks_scheduling(db_session):
    # generated 89 days ago: retention (90d) - margin (1h) => ~23h of life left
    s, svc, _ = await _ctx(db_session, with_image=True, image_age_days=89)
    with pytest.raises(ValidationException) as exc:
        await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(48), time_zone="UTC")
    assert "image expires" in str(exc.value.message)
    assert (await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")).expects_image


async def test_already_expired_image_status_schedules_text_only(db_session):
    s, svc, _ = await _ctx(db_session, with_image=True)
    await db_session.execute(update(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == s.post_id).values(image_status="EXPIRED", image_object_key=None))
    row = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    assert row.expects_image is False  # nothing to expect: the owner's post no longer has an image


# ------------------------------------------------------------------- ownership
async def test_other_users_and_missing_posts_are_not_found(db_session):
    s, svc, _ = await _ctx(db_session)
    stranger = uuid.uuid4()
    for call in (
        svc.create(user_id=stranger, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC"),
        svc.reschedule(user_id=stranger, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC", version=1),
        svc.cancel(user_id=stranger, post_id=s.post_id),
        svc.create(user_id=s.owner_id, post_id=uuid.uuid4(), scheduled_for_local=local_in(2), time_zone="UTC"),
    ):
        with pytest.raises(NotFoundException):
            await call


async def test_second_create_for_an_active_schedule_is_a_conflict(db_session):
    s, svc, _ = await _ctx(db_session)
    await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    with pytest.raises(ConflictException):
        await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(3), time_zone="UTC")


# ------------------------------------------------------------------ reschedule
async def test_reschedule_keeps_the_same_row_and_bumps_the_version(db_session):
    s, svc, _ = await _ctx(db_session)
    first = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    first_id, first_version = first.id, first.version  # the ORM row is refreshed in place by reschedule
    moved = await svc.reschedule(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(5, tz="Asia/Kolkata"), time_zone="Asia/Kolkata", version=first_version)
    assert moved.id == first_id and moved.version == first_version + 1
    assert moved.time_zone == "Asia/Kolkata" and moved.scheduled_for_local == local_in(5, tz="Asia/Kolkata")
    assert abs((moved.scheduled_for - datetime.now(timezone.utc)) - timedelta(hours=5)) < timedelta(minutes=2)
    count = len(list(await db_session.scalars(select(GmbPostSchedule).where(GmbPostSchedule.post_id == s.post_id))))
    assert count == 1


async def test_reschedule_with_a_stale_version_is_a_409_and_changes_nothing(db_session):
    s, svc, _ = await _ctx(db_session)
    first = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    await svc.reschedule(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(3), time_zone="UTC", version=1)
    before = (await GmbPostScheduleRepository(db_session).get_by_id(first.id)).scheduled_for
    with pytest.raises(ConflictException) as exc:
        await svc.reschedule(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(9), time_zone="UTC", version=1)
    assert "changed by someone else" in str(exc.value.message)
    assert (await GmbPostScheduleRepository(db_session).get_by_id(first.id)).scheduled_for == before


async def test_reschedule_is_validated_like_create(db_session):
    s, svc, _ = await _ctx(db_session, location_expires_in=None)
    row = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    for bad in (local_in(-1), local_in(24 * 40)):
        with pytest.raises(ValidationException):
            await svc.reschedule(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=bad, time_zone="UTC", version=row.version)


async def test_reschedule_requires_a_scheduled_schedule(db_session):
    s, svc, _ = await _ctx(db_session)
    with pytest.raises(NotFoundException):
        await svc.reschedule(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC", version=1)
    row = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    await svc.cancel(user_id=s.owner_id, post_id=s.post_id)
    with pytest.raises(ConflictException):
        await svc.reschedule(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(3), time_zone="UTC", version=row.version + 1)
    row2 = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    await db_session.execute(update(GmbPostSchedule).where(GmbPostSchedule.id == row2.id).values(status="PUBLISHING"))
    with pytest.raises(ConflictException) as exc:
        await svc.reschedule(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(3), time_zone="UTC", version=row2.version)
    assert "already being published" in str(exc.value.message)


# ---------------------------------------------------------------------- cancel
async def test_cancel_and_repeated_cancel_are_idempotent(db_session):
    s, svc, _ = await _ctx(db_session)
    row = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    a = await svc.cancel(user_id=s.owner_id, post_id=s.post_id)
    b = await svc.cancel(user_id=s.owner_id, post_id=s.post_id)
    assert a.id == b.id == row.id and b.status == "CANCELLED" and b.cancelled_at is not None
    assert b.failure_reason == "OWNER_CANCELLED"
    assert (await _post(db_session, s.post_id)).workflow_status == "APPROVED"  # the post is untouched


async def test_cancel_with_no_schedule_is_404(db_session):
    s, svc, _ = await _ctx(db_session)
    with pytest.raises(NotFoundException):
        await svc.cancel(user_id=s.owner_id, post_id=s.post_id)


@pytest.mark.parametrize("status,word", [("PUBLISHING", "already being published"), ("PUBLISHED", "already ended"), ("FAILED", "already ended"), ("MISSED", "already ended"), ("UNKNOWN", "already ended")])
async def test_cancel_after_the_worker_won_or_finished_is_an_honest_409(db_session, status, word):
    s, svc, _ = await _ctx(db_session)
    row = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    await db_session.execute(update(GmbPostSchedule).where(GmbPostSchedule.id == row.id).values(status=status))
    with pytest.raises(ConflictException) as exc:
        await svc.cancel(user_id=s.owner_id, post_id=s.post_id)
    assert word in str(exc.value.message)
    assert (await GmbPostScheduleRepository(db_session).get_by_id(row.id)).status == status  # never pretended


# ------------------------------------------------------ edit / publish-now interplay
async def test_edit_cancels_the_schedule_and_requires_reapproval(db_session):
    s, svc, _ = await _ctx(db_session)
    row = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    edited = await svc._publishing.edit(user_id=s.owner_id, post_id=s.post_id, title="T", body="A new body.", cta_text=None)
    sched = await GmbPostScheduleRepository(db_session).get_by_id(row.id)
    assert edited.workflow_status == "EDITED" and edited.edited_body == "A new body."
    assert sched.status == "CANCELLED" and sched.failure_reason == "POST_EDITED" and sched.cancelled_at is not None
    assert await svc.latest_for_post(s.post_id) is None  # effectively unscheduled
    with pytest.raises(ConflictException):  # not approved any more -> cannot be re-scheduled
        await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    await svc._publishing.approve(user_id=s.owner_id, post_id=s.post_id)
    fresh = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    assert fresh.id != row.id and fresh.status == "SCHEDULED"  # a NEW schedule; the old time is not preserved


async def test_edit_is_refused_while_the_scheduler_is_publishing(db_session):
    s, svc, _ = await _ctx(db_session)
    row = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    await db_session.execute(update(GmbPostSchedule).where(GmbPostSchedule.id == row.id).values(status="PUBLISHING"))
    with pytest.raises(ConflictException):
        await svc._publishing.edit(user_id=s.owner_id, post_id=s.post_id, title=None, body="Sneaky edit.", cta_text=None)
    post = await _post(db_session, s.post_id)
    assert post.workflow_status == "APPROVED" and post.edited_body is None  # content untouched


async def test_invalid_edit_does_not_cancel_the_schedule(db_session):
    s, svc, _ = await _ctx(db_session)
    row = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    with pytest.raises(ValidationException):
        await svc._publishing.edit(user_id=s.owner_id, post_id=s.post_id, title=None, body="", cta_text=None)
    assert (await GmbPostScheduleRepository(db_session).get_by_id(row.id)).status == "SCHEDULED"


async def test_publish_now_supersedes_the_schedule_and_publishes_once(db_session):
    client = FakeGoogleBusinessProfileClient()
    store = make_store(schedule_settings())[0]
    s = await seed_post(db_session, store=store)
    svc = graph(db_session, client=client, store=store)
    row = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")

    published = await svc._publishing.publish(user_id=s.owner_id, post_id=s.post_id)

    sched = await GmbPostScheduleRepository(db_session).get_by_id(row.id)
    assert published.workflow_status == "PUBLISHED" and client.create_local_post_calls == 1
    assert sched.status == "CANCELLED" and sched.failure_reason == "SUPERSEDED"
    # the worker can never claim it afterwards
    await make_due(db_session, row.id)
    assert await GmbPostScheduleRepository(db_session).claim(row.id, grace=timedelta(minutes=15)) is None


async def test_publish_now_is_refused_while_the_scheduler_is_publishing(db_session):
    client = FakeGoogleBusinessProfileClient()
    store = make_store(schedule_settings())[0]
    s = await seed_post(db_session, store=store)
    svc = graph(db_session, client=client, store=store)
    row = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    await db_session.execute(update(GmbPostSchedule).where(GmbPostSchedule.id == row.id).values(status="PUBLISHING"))
    with pytest.raises(ConflictException):
        await svc._publishing.publish(user_id=s.owner_id, post_id=s.post_id)
    assert client.create_local_post_calls == 0
    assert (await _post(db_session, s.post_id)).workflow_status == "APPROVED"


async def test_unscheduled_post_publishes_immediately_exactly_as_before(db_session):
    client = FakeGoogleBusinessProfileClient()
    store = make_store(schedule_settings())[0]
    s = await seed_post(db_session, store=store, with_image=True)
    svc = graph(db_session, client=client, store=store)
    published = await svc._publishing.publish(user_id=s.owner_id, post_id=s.post_id)
    assert published.workflow_status == "PUBLISHED" and client.create_local_post_calls == 1
    assert client.create_local_post_call_log[0][1]["media"][0]["sourceUrl"] == store.public_url(store.key_for(s.post_id))
    assert "scheduledTime" not in client.create_local_post_call_log[0][1]


async def test_latest_schedule_visibility_rules(db_session):
    s, svc, _ = await _ctx(db_session)
    assert await svc.latest_for_post(s.post_id) is None
    row = await svc.create(user_id=s.owner_id, post_id=s.post_id, scheduled_for_local=local_in(2), time_zone="UTC")
    assert (await svc.latest_for_post(s.post_id)).id == row.id
    await svc.cancel(user_id=s.owner_id, post_id=s.post_id)
    assert await svc.latest_for_post(s.post_id) is None
    assert await svc.latest_for_posts([s.post_id, uuid.uuid4()]) == {}
