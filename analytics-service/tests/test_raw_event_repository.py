"""Integration tests for `RawEventRepository`, against the real (migrated)
`analytics` schema.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.repositories.raw_event_repository import RawEventRepository
from app.services.event_mapper import EventDimensions
from sendlo_shared.event_bus import UserRegisteredEvent

pytestmark = pytest.mark.asyncio


def _dims(**overrides) -> EventDimensions:
    defaults = dict(source="auth-service", actor_type="USER", product_area="auth")
    defaults.update(overrides)
    return EventDimensions(**defaults)


async def test_record_inserts_new_row(db_session):
    repo = RawEventRepository(db_session)
    event = UserRegisteredEvent(user_id=str(uuid.uuid4()), email="a@b.com")

    inserted = await repo.record(event, _dims(workspace_id=event.user_id))

    assert inserted is True


async def test_record_duplicate_event_id_is_noop():
    """Same reasoning as `test_record_inserts_new_row` but committed for
    real (not the rollback-isolated `db_session`) — this specifically
    exercises the `event_id` UNIQUE constraint across two separate
    transactions, which a savepoint-rollback session can't test."""
    from app.db.session import database

    event = UserRegisteredEvent(user_id=str(uuid.uuid4()), email="dup@test.com")
    dims = _dims(workspace_id=event.user_id)

    async with database.session_scope() as session:
        first = await RawEventRepository(session).record(event, dims)
    async with database.session_scope() as session:
        second = await RawEventRepository(session).record(event, dims)

    assert first is True
    assert second is False  # duplicate event_id, not a second row


async def test_get_for_day_respects_utc_day_boundary(db_session):
    repo = RawEventRepository(db_session)
    day = datetime(2026, 3, 15, tzinfo=timezone.utc).date()

    inside = UserRegisteredEvent(user_id=str(uuid.uuid4()), email="inside@test.com")
    inside.occurred_at = datetime(2026, 3, 15, 12, 0, tzinfo=timezone.utc)
    just_before = UserRegisteredEvent(user_id=str(uuid.uuid4()), email="before@test.com")
    just_before.occurred_at = datetime(2026, 3, 14, 23, 59, 59, tzinfo=timezone.utc)
    just_after = UserRegisteredEvent(user_id=str(uuid.uuid4()), email="after@test.com")
    just_after.occurred_at = datetime(2026, 3, 16, 0, 0, 1, tzinfo=timezone.utc)

    for ev in (inside, just_before, just_after):
        await repo.record(ev, _dims(workspace_id=ev.user_id))

    rows = await repo.get_for_day(day)

    event_ids = {r.event_id for r in rows}
    assert inside.event_id in event_ids
    assert just_before.event_id not in event_ids
    assert just_after.event_id not in event_ids


async def test_get_subscription_lifecycle_events_up_to_filters_by_cutoff_and_name(db_session):
    repo = RawEventRepository(db_session)
    sub_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())

    from sendlo_shared.event_bus import SubscriptionActivatedEvent, SubscriptionCreatedEvent

    created = SubscriptionCreatedEvent(
        user_id=user_id, subscription_id=sub_id, plan_id=str(uuid.uuid4()), status="PENDING",
        plan_name="Pro", billing_interval="MONTHLY", amount=99900, currency="INR", renewal_mode="AUTO",
    )
    created.occurred_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    activated = SubscriptionActivatedEvent(
        user_id=user_id, subscription_id=sub_id, plan_id=str(uuid.uuid4()),
        previous_status="PENDING", plan_name="Pro", billing_interval="MONTHLY",
        amount=99900, currency="INR", renewal_mode="AUTO",
    )
    activated.occurred_at = datetime(2026, 1, 2, tzinfo=timezone.utc)
    too_late = SubscriptionActivatedEvent(
        user_id=user_id, subscription_id=sub_id, plan_id=str(uuid.uuid4()),
        previous_status="PENDING", plan_name="Pro", billing_interval="MONTHLY",
        amount=99900, currency="INR", renewal_mode="AUTO",
    )
    too_late.occurred_at = datetime(2026, 1, 10, tzinfo=timezone.utc)

    from app.services.event_mapper import map_event

    for ev in (created, activated, too_late):
        await repo.record(ev, map_event(ev))

    cutoff = datetime(2026, 1, 5, tzinfo=timezone.utc)
    rows = await repo.get_subscription_lifecycle_events_up_to(cutoff)

    event_ids = {r.event_id for r in rows}
    assert created.event_id in event_ids
    assert activated.event_id in event_ids
    assert too_late.event_id not in event_ids


async def test_record_client_event_inserts_and_dedups(db_session):
    repo = RawEventRepository(db_session)
    event_id = str(uuid.uuid4())
    kwargs = dict(
        event_id=event_id, event_name="screen_view", occurred_at=datetime.now(timezone.utc),
        workspace_id=str(uuid.uuid4()), actor_id=str(uuid.uuid4()), properties={"screen": "home"}, platform="web",
    )

    first = await repo.record_client_event(**kwargs)
    second = await repo.record_client_event(**kwargs)

    assert first is True
    assert second is False
