"""End-to-end tests for the automation_matched_consumer worker, against real
RabbitMQ, real Redis (consumer idempotency + DLQ), and the real, migrated
`instagram.message_deliveries` table — not mocked. Mirrors
automation-service's `test_comment_consumer.py` structure.
"""

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.db.session import database
from app.repositories.message_delivery_repository import MessageDeliveryRepository
from app.workers import automation_matched_consumer
from sendlo_shared.event_bus import AutomationMatchedEvent, EventPublisher
from sendlo_shared.rabbitmq import RabbitMQClient
from sendlo_shared.redis import RedisClient

RABBITMQ_URL = "amqp://sendlo:sendlo@localhost:5672/"


@pytest_asyncio.fixture(autouse=True)
async def _fresh_worker_connections():
    """Same cross-test-event-loop reasoning as automation-service's worker
    tests: module-level singleton connections must be rebuilt per test.
    """
    await automation_matched_consumer.rabbitmq_client.connect()
    automation_matched_consumer.redis_client = RedisClient(get_settings().redis_url)
    yield
    await automation_matched_consumer.rabbitmq_client.close()
    await automation_matched_consumer.redis_client.close()
    await database.dispose()


def _make_event(**overrides) -> AutomationMatchedEvent:
    defaults = dict(
        automation_id=str(uuid.uuid4()),
        user_id=str(uuid.uuid4()),
        instagram_account_id=str(uuid.uuid4()),
        comment_id=f"comment-{uuid.uuid4().hex[:8]}",
        recipient_id="fan-1",
        matched_keyword="guide",
        message="Here's your guide!",
        comment_created_at=datetime.now(timezone.utc),
    )
    defaults.update(overrides)
    return AutomationMatchedEvent(**defaults)


@pytest.mark.asyncio
async def test_handle_automation_matched_records_pending_delivery():
    event = _make_event()

    await automation_matched_consumer.handle_automation_matched(event)

    async with database.session_scope() as session:
        repo = MessageDeliveryRepository(session)
        delivery = await repo.get_by_event_id(event.event_id)

    assert delivery is not None
    assert delivery.recipient_id == "fan-1"
    assert delivery.comment_id == event.comment_id
    assert delivery.message == "Here's your guide!"
    assert str(delivery.automation_id) == event.automation_id


@pytest.mark.asyncio
async def test_handle_automation_matched_is_idempotent_on_duplicate_event_id():
    event = _make_event()

    await automation_matched_consumer.handle_automation_matched(event)
    await automation_matched_consumer.handle_automation_matched(event)  # same event_id

    async with database.session_scope() as session:
        repo = MessageDeliveryRepository(session)
        delivery = await repo.get_by_event_id(event.event_id)

    assert delivery is not None  # exactly one row exists; no exception raised on the repeat


@pytest.mark.asyncio
async def test_dry_run_event_is_skipped_without_recording_a_delivery():
    event = _make_event(dry_run=True)

    await automation_matched_consumer.handle_automation_matched(event)

    async with database.session_scope() as session:
        repo = MessageDeliveryRepository(session)
        delivery = await repo.get_by_event_id(event.event_id)

    assert delivery is None


@pytest.mark.asyncio
async def test_consumer_receives_published_automation_matched_event():
    """A real `AutomationMatchedEvent` published to the shared exchange is
    actually delivered to and processed by the DLQ-bound consumer queue.
    """
    queue_name = f"test-{get_settings().automation_matched_queue}-{uuid.uuid4().hex[:8]}"
    received: list[AutomationMatchedEvent] = []

    async def spy_handler(event):
        received.append(event)
        await automation_matched_consumer.handle_automation_matched(event)

    from sendlo_shared.event_bus import EventConsumer
    from sendlo_shared.rabbitmq import dead_letter_queue_arguments, declare_dead_letter_queue

    consumer = EventConsumer(
        automation_matched_consumer.rabbitmq_client, redis_client=automation_matched_consumer.redis_client
    )
    dead_letter_routing_key = f"dead-{uuid.uuid4().hex[:8]}"
    await declare_dead_letter_queue(
        automation_matched_consumer.rabbitmq_client, queue_name=queue_name, routing_key=dead_letter_routing_key
    )
    await consumer.consume(
        queue_name=queue_name,
        routing_keys=["automation.matched"],
        handler=spy_handler,
        queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=dead_letter_routing_key),
    )

    publisher = EventPublisher(automation_matched_consumer.rabbitmq_client)
    event = _make_event()
    await publisher.publish(event)
    await asyncio.sleep(0.5)

    assert len(received) == 1
    assert received[0].comment_id == event.comment_id
