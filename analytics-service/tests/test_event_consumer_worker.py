"""Tests for `handle_event` — the per-message handler
`app/workers/event_consumer_worker.py` wires into `EventConsumer.consume`.
Calls it directly (no real RabbitMQ needed) against the real DB, same
pattern as `capability_cache_consumer`'s own test suite would use.
"""

import uuid

import pytest

from app.db.session import database
from app.repositories.raw_event_repository import RawEventRepository
from app.workers.event_consumer_worker import handle_event
from sendlo_shared.event_bus import UserRegisteredEvent

pytestmark = pytest.mark.asyncio


async def test_handle_event_ingests_into_raw_events():
    event = UserRegisteredEvent(user_id=str(uuid.uuid4()), email=f"{uuid.uuid4().hex}@test.com")

    await handle_event(event)

    async with database.session_scope() as session:
        rows = await RawEventRepository(session).get_for_day(event.occurred_at.date())
    assert any(r.event_id == event.event_id for r in rows)


async def test_handle_event_is_idempotent_on_redelivery():
    event = UserRegisteredEvent(user_id=str(uuid.uuid4()), email=f"{uuid.uuid4().hex}@test.com")

    await handle_event(event)
    await handle_event(event)  # simulated RabbitMQ redelivery of the same message

    async with database.session_scope() as session:
        rows = await RawEventRepository(session).get_for_day(event.occurred_at.date())
    matching = [r for r in rows if r.event_id == event.event_id]
    assert len(matching) == 1
