"""End-to-end test for `EventConsumer` idempotency and DLQ wiring against
real RabbitMQ and real Redis (docker-compose) — not mocked, since the whole
point is verifying actual broker/consumer behavior (redelivery skip,
release-on-failure, dead-lettering).
"""

import asyncio
import uuid

import pytest
import pytest_asyncio

from sendlo_shared.constants import DEFAULT_DEAD_LETTER_EXCHANGE
from sendlo_shared.event_bus import CommentReceivedEvent, EventConsumer, EventPublisher
from sendlo_shared.rabbitmq import (
    RabbitMQClient,
    dead_letter_queue_arguments,
    declare_dead_letter_queue,
)
from sendlo_shared.redis import RedisClient

RABBITMQ_URL = "amqp://sendlo:sendlo@localhost:5672/"
REDIS_URL = "redis://localhost:6379/0"


@pytest_asyncio.fixture
async def rabbitmq_client():
    client = RabbitMQClient(RABBITMQ_URL)
    await client.connect()
    yield client
    await client.close()


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(REDIS_URL)
    await client.client.flushdb()
    yield client
    await client.close()


def _make_event() -> CommentReceivedEvent:
    return CommentReceivedEvent(
        instagram_account_id="acct-1",
        media_id="media-1",
        comment_id=f"comment-{uuid.uuid4().hex[:8]}",
        commenter_instagram_id="user-1",
        comment_text="link",
    )


@pytest.mark.asyncio
async def test_consumer_processes_event_exactly_once(rabbitmq_client, redis_client):
    queue_name = f"test-queue-{uuid.uuid4().hex[:8]}"
    publisher = EventPublisher(rabbitmq_client)
    consumer = EventConsumer(rabbitmq_client, redis_client=redis_client)

    received: list[CommentReceivedEvent] = []

    async def handler(event):
        received.append(event)

    await consumer.consume(queue_name=queue_name, routing_keys=["comment.received"], handler=handler)

    event = _make_event()
    await publisher.publish(event)
    await asyncio.sleep(0.5)  # let aio-pika deliver

    assert len(received) == 1
    assert received[0].event_id == event.event_id


@pytest.mark.asyncio
async def test_republishing_same_event_id_is_deduped(rabbitmq_client, redis_client):
    """Simulates RabbitMQ redelivery: the exact same event_id arriving twice
    must only be handled once.
    """
    queue_name = f"test-queue-{uuid.uuid4().hex[:8]}"
    publisher = EventPublisher(rabbitmq_client)
    consumer = EventConsumer(rabbitmq_client, redis_client=redis_client)

    call_count = 0

    async def handler(event):
        nonlocal call_count
        call_count += 1

    await consumer.consume(queue_name=queue_name, routing_keys=["comment.received"], handler=handler)

    event = _make_event()
    await publisher.publish(event)
    await publisher.publish(event)  # same event_id, republished
    await asyncio.sleep(0.5)

    assert call_count == 1


@pytest.mark.asyncio
async def test_failed_handler_releases_lock_for_legitimate_retry(rabbitmq_client, redis_client):
    """A handler that raises must not permanently block a future retry of
    the same event_id (e.g. a manual DLQ replay) — see the correctness note
    in `EventConsumer.consume`.
    """
    queue_name = f"test-queue-{uuid.uuid4().hex[:8]}"
    publisher = EventPublisher(rabbitmq_client)
    consumer = EventConsumer(rabbitmq_client, redis_client=redis_client)
    event = _make_event()

    attempts: list[int] = []

    async def failing_then_succeeding_handler(received_event):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("simulated transient failure")

    await consumer.consume(
        queue_name=queue_name, routing_keys=["comment.received"], handler=failing_then_succeeding_handler
    )
    await publisher.publish(event)
    await asyncio.sleep(0.5)
    assert len(attempts) == 1  # first attempt failed

    # Simulate a manual retry of the same event_id after the failure.
    await publisher.publish(event)
    await asyncio.sleep(0.5)
    assert len(attempts) == 2  # retry was NOT blocked by the failed first attempt


@pytest.mark.asyncio
async def test_dead_letter_queue_receives_messages_from_failed_handler(rabbitmq_client):
    """A handler that always raises: the message should end up on the DLQ,
    not requeued forever or silently dropped.
    """
    queue_name = f"test-dlq-source-{uuid.uuid4().hex[:8]}"
    dead_letter_routing_key = f"dead.{uuid.uuid4().hex[:8]}"
    publisher = EventPublisher(rabbitmq_client)
    consumer = EventConsumer(rabbitmq_client)  # no redis: test raw DLQ routing, not idempotency

    await declare_dead_letter_queue(
        rabbitmq_client, queue_name=queue_name, routing_key=dead_letter_routing_key
    )

    async def always_failing_handler(event):
        raise RuntimeError("always fails")

    await consumer.consume(
        queue_name=queue_name,
        routing_keys=["comment.received"],
        handler=always_failing_handler,
        queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=dead_letter_routing_key),
    )

    await publisher.publish(_make_event())
    await asyncio.sleep(0.5)

    # Inspect the DLQ directly via the raw client, bypassing EventConsumer.
    dlq = await rabbitmq_client.declare_queue(f"{queue_name}.dlq", durable=True)
    incoming = await dlq.get(timeout=5, fail=False)
    assert incoming is not None
    await incoming.ack()
