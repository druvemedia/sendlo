"""Unified Notifications Phase 1: gmb-service's side of the event integration.

Covers the review event's first-sync flag, the transactional outbox (`gmb_event_outbox`) that
carries the reply and scheduled-post outcome events, and the `gmb-event-publisher` worker that
drains it. Real migrated `gmb` schema through the rolled-back `db_session`; Google, Redis and
RabbitMQ are faked. Nothing here reaches a real provider or broker.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.core.config import Settings, get_settings
from app.models.gmb_account import GmbAccount
from app.models.gmb_event_outbox import OUTBOX_FAILED, OUTBOX_PENDING, OUTBOX_PUBLISHED, GmbEventOutbox
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_reply_generation_attempt import GmbReplyGenerationAttempt
from app.repositories.gmb_event_outbox_repository import GmbEventOutboxRepository
from app.services.google_client import GooglePermissionDeniedError
from app.workers import gmb_event_publisher
from sendlo_shared.event_bus import (
    GmbPostFailedEvent,
    GmbPostPublishedEvent,
    GmbReplyPublishedEvent,
    GmbReviewDiscoveredEvent,
)
from sendlo_shared.exceptions import ExternalServiceException
from tests.fake_event_publisher import FakeEventPublisher
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.image_test_utils import FakeRedis, make_store
from tests.outbox_test_utils import committed_outbox_count
from tests.schedule_test_utils import graph, insert_schedule, schedule_settings, seed_post
from tests.test_gmb_reply_publishing_service import _approved_review, _enabled_location_with_review, _make_service
from tests.test_review_sync_service import _LOCATION_RESOURCE, _review, _setup

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(autouse=True)
async def _outbox_isolation():
    """Every test here counts outbox rows exactly, and the publisher drains every due row, so each
    test must start from an outbox with no committed rows and must leave none behind (its own rows
    live in the rolled-back `db_session`). Leftovers are reported, never filtered out: they mean a
    committed-data test's cleanup missed `tests.outbox_test_utils.delete_outbox_for_location`."""
    leftover = await committed_outbox_count()
    assert leftover == 0, f"{leftover} committed gmb_event_outbox rows were left behind by an earlier test"
    yield
    committed = await committed_outbox_count()
    assert committed == 0, f"this test committed {committed} gmb_event_outbox rows; it must not commit any"


async def _outbox(db, **where) -> list[GmbEventOutbox]:
    stmt = select(GmbEventOutbox).order_by(GmbEventOutbox.created_at, GmbEventOutbox.id)
    for column, value in where.items():
        stmt = stmt.where(getattr(GmbEventOutbox, column) == value)
    return list((await db.execute(stmt.execution_options(populate_existing=True))).scalars().all())


# --------------------------------------------------------------------- review sync flag
async def test_first_sync_marks_reviews_as_initial_and_later_syncs_do_not(db_session):
    sync_service, location, account, _repo, events, client = await _setup(db_session)
    client.review_pages[_LOCATION_RESOURCE] = [{"reviews": [_review(review_id="old-1", create_time="2026-01-01T00:00:00Z")]}]
    await sync_service.sync_location(location=location, account=account)

    client.review_pages[_LOCATION_RESOURCE] = [
        {"reviews": [_review(review_id="old-1", create_time="2026-01-01T00:00:00Z"), _review(review_id="new-1")]}
    ]
    await sync_service.sync_location(location=location, account=account)

    discovered = [e for e in events.published if isinstance(e, GmbReviewDiscoveredEvent)]
    assert [(e.google_review_id, e.is_new, e.initial_sync) for e in discovered] == [
        ("old-1", True, True),
        ("new-1", True, False),
    ]
    assert discovered[0].google_create_time == datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert discovered[1].google_create_time == datetime(2026, 8, 1, tzinfo=timezone.utc)


async def test_review_update_on_a_later_sync_is_not_new_and_not_initial(db_session):
    sync_service, location, account, _repo, events, client = await _setup(db_session)
    client.review_pages[_LOCATION_RESOURCE] = [{"reviews": [_review()]}]
    await sync_service.sync_location(location=location, account=account)
    client.review_pages[_LOCATION_RESOURCE] = [{"reviews": [_review(comment="Edited", update_time="2026-08-02T00:00:00Z")]}]
    await sync_service.sync_location(location=location, account=account)

    second = [e for e in events.published if isinstance(e, GmbReviewDiscoveredEvent)][1]
    assert second.is_new is False and second.initial_sync is False


# --------------------------------------------------------------------- reply outcome
async def test_owner_reply_publish_writes_one_outbox_row_for_the_account_owner(db_session):
    owner_id = uuid.uuid4()
    service, review, _client = await _approved_review(db_session, owner_id)
    service._redis = FakeRedis()
    await service.publish(user_id=owner_id, review_id=review.id)

    rows = await _outbox(db_session, event_name="gmb.reply.published")
    assert len(rows) == 1
    row = rows[0]
    assert row.status == OUTBOX_PENDING and row.user_id == str(owner_id) and row.publish_attempts == 0
    event = GmbReplyPublishedEvent.model_validate(row.payload)
    attempt = await db_session.scalar(
        select(GmbReplyGenerationAttempt).where(GmbReplyGenerationAttempt.gmb_review_id == review.id)
    )
    assert event.user_id == str(owner_id)
    assert event.gmb_review_id == str(review.id) and event.gmb_location_id == str(review.gmb_location_id)
    assert event.reply_attempt_id == str(attempt.id) and event.origin == "OWNER"
    # identifiers only: no review or reply text ever enters the outbox
    serialized = json.dumps(row.payload)
    assert "Thank you so much" not in serialized and "Great!" not in serialized


async def test_repeated_publish_does_not_announce_the_reply_twice(db_session):
    owner_id = uuid.uuid4()
    service, review, _client = await _approved_review(db_session, owner_id)
    service._redis = FakeRedis()
    await service.publish(user_id=owner_id, review_id=review.id)
    await service.publish(user_id=owner_id, review_id=review.id)
    assert len(await _outbox(db_session, event_name="gmb.reply.published")) == 1


async def test_failed_reply_publish_writes_no_outbox_row(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, client = await _approved_review(db_session, owner_id, client=client)
    service._redis = FakeRedis()
    client.update_review_reply_queue[review.google_review_resource] = [GooglePermissionDeniedError("denied")]
    with pytest.raises(ExternalServiceException):
        await service.publish(user_id=owner_id, review_id=review.id)
    assert await _outbox(db_session) == []


async def test_automation_reply_carries_its_origin(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    _location, review = await _enabled_location_with_review(db_session, owner_id, client=client)
    service = _make_service(db_session, client=client, redis=FakeRedis())
    await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)
    await service.approve(user_id=owner_id, review_id=review.id)
    attempt = await db_session.scalar(
        select(GmbReplyGenerationAttempt).where(GmbReplyGenerationAttempt.gmb_review_id == review.id)
    )
    attempt.origin = "AUTOMATION"
    await service._mark_published(attempt)

    (row,) = await _outbox(db_session, event_name="gmb.reply.published")
    assert GmbReplyPublishedEvent.model_validate(row.payload).origin == "AUTOMATION"
    assert row.user_id == str(owner_id)


# --------------------------------------------------------------------- scheduled post outcome
async def _due(db, *, client=None, minutes_ago=1, **seed):
    client = client or FakeGoogleBusinessProfileClient()
    store, _fake = make_store(schedule_settings())
    seeded = await seed_post(db, store=store, **seed)
    row = await insert_schedule(db, seeded, minutes_ago=minutes_ago, expects_image=False, image_object_key=None)
    return seeded, row, graph(db, client=client, store=store, redis=FakeRedis()), client


async def test_scheduled_publish_announces_post_published_to_the_scheduler(db_session):
    seeded, row, svc, _client = await _due(db_session)
    assert await svc.run_due(row.id) == "published"

    (out,) = await _outbox(db_session)
    event = GmbPostPublishedEvent.model_validate(out.payload)
    assert out.event_name == "gmb.post.published" and out.user_id == str(seeded.owner_id)
    assert event.post_id == str(seeded.post_id) and event.schedule_id == str(row.id)
    assert event.gmb_location_id == str(seeded.location_id) and event.trigger == "SCHEDULED"


async def test_scheduled_publish_failure_announces_post_failed(db_session):
    client = FakeGoogleBusinessProfileClient()
    seeded, row, svc, client = await _due(db_session, client=client)
    client.create_local_post_queue[seeded.location_resource] = [GooglePermissionDeniedError("403")]
    assert await svc.run_due(row.id) == "failed"

    (out,) = await _outbox(db_session)
    event = GmbPostFailedEvent.model_validate(out.payload)
    assert out.event_name == "gmb.post.failed"
    assert (event.outcome, event.reason, event.user_id) == ("FAILED", "PUBLISH_FAILED", str(seeded.owner_id))


async def test_unknown_outcome_announces_post_failed_with_unknown(db_session):
    client = FakeGoogleBusinessProfileClient()
    seeded, row, svc, client = await _due(db_session, client=client)
    client.create_local_post_queue[seeded.location_resource] = [
        ExternalServiceException("Google localPosts.create failed: timed out")
    ]
    assert await svc.run_due(row.id) == "unknown"
    (out,) = await _outbox(db_session)
    assert GmbPostFailedEvent.model_validate(out.payload).outcome == "UNKNOWN"


async def test_overdue_schedule_announces_missed_once(db_session):
    seeded, row, svc, _client = await _due(db_session, minutes_ago=20)
    assert await svc.mark_overdue() == 1
    assert await svc.mark_overdue() == 0

    (out,) = await _outbox(db_session)
    event = GmbPostFailedEvent.model_validate(out.payload)
    assert (event.outcome, event.reason, event.schedule_id) == ("MISSED", "OVERDUE", str(row.id))
    assert out.user_id == str(seeded.owner_id)


async def test_schedule_by_a_previous_owner_announces_nothing(db_session):
    seeded, row, svc, _client = await _due(db_session)
    await db_session.execute(update(GmbAccount).where(GmbAccount.id == seeded.account_id).values(user_id=uuid.uuid4()))
    assert await svc.run_due(row.id) == "failed"
    assert await _outbox(db_session) == []  # neither the old owner nor the new one is told


async def test_cancelled_outcome_announces_nothing(db_session):
    seeded, row, svc, _client = await _due(db_session)
    await db_session.execute(
        update(GmbPostGenerationAttempt)
        .where(GmbPostGenerationAttempt.id == seeded.post_id)
        .values(workflow_status="PUBLISHED", published_at=datetime.now(timezone.utc))
    )
    assert await svc.run_due(row.id) == "cancelled"
    assert await _outbox(db_session) == []


async def test_a_second_run_of_the_same_schedule_announces_nothing_more(db_session):
    _seeded, row, svc, _client = await _due(db_session)
    assert await svc.run_due(row.id) == "published"
    assert await svc.run_due(row.id) == "claim_lost"
    assert len(await _outbox(db_session)) == 1


async def test_outbox_row_is_discarded_with_a_rolled_back_transaction(db_session):
    async with db_session.begin_nested() as nested:
        GmbEventOutboxRepository(db_session).enqueue(
            GmbPostPublishedEvent(user_id=str(uuid.uuid4()), gmb_location_id="l", post_id="p", schedule_id="s")
        )
        await db_session.flush()
        assert len(await _outbox(db_session)) == 1
        await nested.rollback()
    assert await _outbox(db_session) == []


# --------------------------------------------------------------------- publisher worker
def _settings(**overrides) -> Settings:
    return get_settings().model_copy(update=overrides)


def _enqueue(db, user_id: uuid.UUID | None = None) -> GmbPostPublishedEvent:
    event = GmbPostPublishedEvent(
        user_id=str(user_id or uuid.uuid4()), gmb_location_id="loc", post_id="post", schedule_id="sched"
    )
    GmbEventOutboxRepository(db).enqueue(event)
    return event


class _FailingPublisher:
    def __init__(self) -> None:
        self.calls = 0

    async def publish(self, event) -> None:  # noqa: ARG002
        self.calls += 1
        raise ConnectionError("broker down")


@pytest.fixture
def routed(monkeypatch, db_session):
    """Points the worker's `database.session_scope()` at the rolled-back test session."""

    class _Db:
        @contextlib.asynccontextmanager
        async def session_scope(self):
            yield db_session
            await db_session.flush()

    monkeypatch.setattr(gmb_event_publisher, "database", _Db())
    return monkeypatch


async def test_publisher_sends_the_stored_event_unchanged_and_marks_it_published(db_session, routed):
    event = _enqueue(db_session)
    await db_session.flush()
    fake = FakeEventPublisher()
    routed.setattr(gmb_event_publisher, "event_publisher", fake)

    assert await gmb_event_publisher.run_once(settings=_settings()) == 1
    assert [e.event_id for e in fake.published] == [event.event_id]
    assert isinstance(fake.published[0], GmbPostPublishedEvent)
    (row,) = await _outbox(db_session)
    assert row.status == OUTBOX_PUBLISHED and row.published_at is not None and row.publish_attempts == 1

    assert await gmb_event_publisher.run_once(settings=_settings()) == 0  # never sent twice
    assert len(fake.published) == 1


async def test_publish_error_schedules_a_retry_and_hides_the_row_until_due(db_session, routed):
    _enqueue(db_session)
    await db_session.flush()
    failing = _FailingPublisher()
    routed.setattr(gmb_event_publisher, "event_publisher", failing)

    assert await gmb_event_publisher.run_once(settings=_settings()) == 1
    (row,) = await _outbox(db_session)
    assert row.status == OUTBOX_PENDING and row.publish_attempts == 1
    assert row.next_retry_at is not None and row.last_error.startswith("ConnectionError at ")
    assert await gmb_event_publisher.run_once(settings=_settings()) == 0  # not yet due
    assert failing.calls == 1


async def test_publish_error_at_the_attempt_limit_fails_the_row(db_session, routed):
    _enqueue(db_session)
    await db_session.flush()
    (row,) = await _outbox(db_session)
    row.publish_attempts = 2
    await db_session.flush()
    routed.setattr(gmb_event_publisher, "event_publisher", _FailingPublisher())

    await gmb_event_publisher.run_once(settings=_settings(gmb_event_outbox_max_publish_attempts=3))
    (row,) = await _outbox(db_session)
    assert row.status == OUTBOX_FAILED and row.publish_attempts == 3 and row.next_retry_at is None


@pytest.mark.parametrize(
    ("event_name", "payload"),
    [("gmb.does.not.exist", {"event_id": "x"}), ("gmb.post.published", {"user_id": "u"})],
)
async def test_unknown_or_invalid_rows_fail_without_publishing(db_session, routed, event_name, payload):
    db_session.add(GmbEventOutbox(event_name=event_name, payload=payload, user_id="u", status=OUTBOX_PENDING))
    await db_session.flush()
    fake = FakeEventPublisher()
    routed.setattr(gmb_event_publisher, "event_publisher", fake)

    await gmb_event_publisher.run_once(settings=_settings())
    (row,) = await _outbox(db_session)
    assert row.status == OUTBOX_FAILED and fake.published == []


async def test_publisher_prunes_only_old_published_rows(db_session, routed):
    for _ in range(3):
        _enqueue(db_session)
    await db_session.flush()
    old, recent, pending = await _outbox(db_session)
    now = datetime.now(timezone.utc)
    old.status, old.published_at = OUTBOX_PUBLISHED, now - timedelta(days=8)
    recent.status, recent.published_at = OUTBOX_PUBLISHED, now - timedelta(days=1)
    pending.next_retry_at = now + timedelta(hours=1)  # keep it out of this pass's publish batch
    await db_session.flush()
    routed.setattr(gmb_event_publisher, "event_publisher", FakeEventPublisher())

    await gmb_event_publisher.run_once(settings=_settings(gmb_event_outbox_retention_days=7))
    assert {r.id for r in await _outbox(db_session)} == {recent.id, pending.id}


async def test_delete_for_user_removes_only_that_users_rows(db_session):
    mine, theirs = uuid.uuid4(), uuid.uuid4()
    _enqueue(db_session, mine)
    _enqueue(db_session, mine)
    _enqueue(db_session, theirs)
    await db_session.flush()
    assert await GmbEventOutboxRepository(db_session).delete_for_user(mine) == 2
    assert [r.user_id for r in await _outbox(db_session)] == [str(theirs)]
