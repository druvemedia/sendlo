"""End-to-end tests for the comment consumer worker, against real RabbitMQ
and real Redis (consumer idempotency + DLQ) — not mocked. Milestone 6 scope
only proves the pipe works; `handle_comment_received`'s actual matching
logic lands in Milestone 7.
"""

import asyncio
import uuid

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.db.session import database
from app.workers import comment_consumer
from sendlo_shared.event_bus import CommentReceivedEvent, EventPublisher
from sendlo_shared.rabbitmq import RabbitMQClient
from sendlo_shared.redis import RedisClient

RABBITMQ_URL = "amqp://sendlo:sendlo@localhost:5672/"


@pytest_asyncio.fixture(autouse=True)
async def _fresh_worker_connections():
    """Same cross-test-event-loop reasoning as webhook-service's outbox
    worker tests: module-level singleton connections (Redis, RabbitMQ, and —
    since Milestone 7's `handle_comment_received` now does real DB work —
    the SQLAlchemy engine) must be rebuilt/disposed per test to avoid
    reusing a socket bound to a previous test's closed loop.
    """
    await comment_consumer.rabbitmq_client.connect()
    comment_consumer.redis_client = RedisClient(get_settings().redis_url)
    await comment_consumer.redis_client.client.flushdb()
    yield
    await comment_consumer.rabbitmq_client.close()
    await comment_consumer.redis_client.close()
    await database.dispose()


def _make_event() -> CommentReceivedEvent:
    # A real (if unregistered) UUID: since Milestone 7, `handle_comment_received`
    # actually parses this as `uuid.UUID(...)` on the way to the matcher, so a
    # placeholder string like "acct-1" would raise `ValueError` before ever
    # reaching "no automation matched".
    return CommentReceivedEvent(
        instagram_account_id=str(uuid.uuid4()),
        media_id="media-1",
        comment_id=f"comment-{uuid.uuid4().hex[:8]}",
        commenter_instagram_id="user-1",
        comment_text="link",
    )


@pytest.mark.asyncio
async def test_handle_comment_received_does_not_raise_when_nothing_matches():
    """No automation exists for this (random) account — the Automation
    Engine (Milestone 7) must treat "no match" as a normal outcome, not an
    error. The full match -> publish path is covered by
    `test_e2e_comment_to_match.py`.
    """
    await comment_consumer.handle_comment_received(_make_event())


@pytest.mark.asyncio
async def test_consumer_receives_published_comment_event():
    """A real `CommentReceivedEvent` published to the shared exchange is
    actually delivered to and processed by the DLQ-bound consumer queue.
    """
    queue_name = f"test-{get_settings().comment_events_queue}-{uuid.uuid4().hex[:8]}"
    received: list[CommentReceivedEvent] = []

    async def spy_handler(event):
        received.append(event)
        await comment_consumer.handle_comment_received(event)

    from sendlo_shared.event_bus import EventConsumer
    from sendlo_shared.rabbitmq import dead_letter_queue_arguments, declare_dead_letter_queue

    consumer = EventConsumer(comment_consumer.rabbitmq_client, redis_client=comment_consumer.redis_client)
    dead_letter_routing_key = f"dead-{uuid.uuid4().hex[:8]}"
    await declare_dead_letter_queue(
        comment_consumer.rabbitmq_client, queue_name=queue_name, routing_key=dead_letter_routing_key
    )
    await consumer.consume(
        queue_name=queue_name,
        routing_keys=["comment.received"],
        handler=spy_handler,
        queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=dead_letter_routing_key),
    )

    publisher = EventPublisher(comment_consumer.rabbitmq_client)
    event = _make_event()
    await publisher.publish(event)
    await asyncio.sleep(0.5)

    assert len(received) == 1
    assert received[0].comment_id == event.comment_id


@pytest.mark.asyncio
async def test_duplicate_delivery_is_processed_once():
    queue_name = f"test-{get_settings().comment_events_queue}-{uuid.uuid4().hex[:8]}"
    call_count = 0

    async def counting_handler(event):
        nonlocal call_count
        call_count += 1

    from sendlo_shared.event_bus import EventConsumer

    consumer = EventConsumer(comment_consumer.rabbitmq_client, redis_client=comment_consumer.redis_client)
    await consumer.consume(queue_name=queue_name, routing_keys=["comment.received"], handler=counting_handler)

    publisher = EventPublisher(comment_consumer.rabbitmq_client)
    event = _make_event()
    await publisher.publish(event)
    await publisher.publish(event)  # same event_id
    await asyncio.sleep(0.5)

    assert call_count == 1
