"""End-to-end tests for the `watermark_cache_consumer` worker, against real
RabbitMQ and real Redis — not mocked. Mirrors automation-service's
`test_capability_cache_consumer.py` (same pattern, aimed at
`EntitlementChangedEvent` instead of `CapabilityChangedEvent`).

Usage & Limits Tracking, Phase 2: this worker now also writes the
`entitlement:{user_id}` cache key (limits + billing period) from the same
event — see `test_handle_entitlement_changed_also_writes_the_entitlement_cache`.
"""

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.workers import watermark_cache_consumer
from sendlo_shared.cache import EntitlementCacheEntry, WatermarkCacheEntry, WatermarkConfig, entitlement_cache_key, watermark_cache_key
from sendlo_shared.event_bus import EntitlementChangedEvent, EventPublisher
from sendlo_shared.rabbitmq import RabbitMQClient
from sendlo_shared.redis import RedisClient

from tests.redis_test_utils import isolated_redis_url

RABBITMQ_URL = get_settings().rabbitmq_url


@pytest_asyncio.fixture(autouse=True)
async def _fresh_worker_connections():
    """Same cross-test-event-loop reasoning as every other worker test in
    this codebase: module-level singleton connections must be rebuilt per
    test."""
    watermark_cache_consumer.redis_client = RedisClient(isolated_redis_url())
    await watermark_cache_consumer.redis_client.client.flushdb()
    await watermark_cache_consumer.rabbitmq_client.connect()
    yield
    await watermark_cache_consumer.rabbitmq_client.close()
    await watermark_cache_consumer.redis_client.close()


@pytest.mark.asyncio
async def test_handle_entitlement_changed_writes_redis_directly():
    user_id = str(uuid.uuid4())
    event = EntitlementChangedEvent(
        user_id=user_id, plan_id=str(uuid.uuid4()), subscription_active=True,
        watermark=WatermarkConfig(enabled=False, type="text", text=None, position="footer"),
    )

    await watermark_cache_consumer.handle_entitlement_changed(event)

    cached = await watermark_cache_consumer.redis_client.get_json(watermark_cache_key(user_id))
    assert WatermarkCacheEntry.model_validate(cached) == WatermarkCacheEntry(
        subscription_active=True,
        watermark=WatermarkConfig(enabled=False, type="text", text=None, position="footer"),
    )


@pytest.mark.asyncio
async def test_handle_entitlement_changed_with_no_watermark_key_configured():
    """A plan with no `features.branding.watermark` key at all — `watermark`
    on the event is `None`, distinct from `WatermarkConfig(enabled=False)`
    (an explicit off)."""
    user_id = str(uuid.uuid4())
    event = EntitlementChangedEvent(
        user_id=user_id, plan_id=str(uuid.uuid4()), subscription_active=True, watermark=None
    )

    await watermark_cache_consumer.handle_entitlement_changed(event)

    cached = await watermark_cache_consumer.redis_client.get_json(watermark_cache_key(user_id))
    entry = WatermarkCacheEntry.model_validate(cached)
    assert entry.subscription_active is True
    assert entry.watermark is None


@pytest.mark.asyncio
async def test_handle_entitlement_changed_also_writes_the_entitlement_cache():
    user_id = str(uuid.uuid4())
    plan_id = str(uuid.uuid4())
    period_start = datetime(2026, 8, 1, tzinfo=timezone.utc)
    period_end = datetime(2026, 9, 1, tzinfo=timezone.utc)
    event = EntitlementChangedEvent(
        user_id=user_id,
        plan_id=plan_id,
        subscription_active=True,
        limits={"monthly_dm": 10000, "accounts": 3},
        features={"workflow": {"follow_gate": True}},
        period_start=period_start,
        period_end=period_end,
    )

    await watermark_cache_consumer.handle_entitlement_changed(event)

    cached = await watermark_cache_consumer.redis_client.get_json(entitlement_cache_key(user_id))
    entry = EntitlementCacheEntry.model_validate(cached)
    assert entry.subscription_active is True
    assert entry.plan_id == plan_id
    assert entry.limits == {"monthly_dm": 10000, "accounts": 3}
    assert entry.features == {"workflow": {"follow_gate": True}}
    assert entry.period_start == period_start
    assert entry.period_end == period_end


@pytest.mark.asyncio
async def test_consumer_receives_published_entitlement_changed_event():
    """A real `EntitlementChangedEvent` published to the shared exchange is
    actually delivered to and processed by the DLQ-bound consumer queue."""
    user_id = str(uuid.uuid4())
    queue_name = f"test-{get_settings().watermark_events_queue}-{uuid.uuid4().hex[:8]}"

    from sendlo_shared.event_bus import EventConsumer
    from sendlo_shared.rabbitmq import dead_letter_queue_arguments, declare_dead_letter_queue

    received = []

    async def spy_handler(event):
        received.append(event)
        await watermark_cache_consumer.handle_entitlement_changed(event)

    consumer = EventConsumer(
        watermark_cache_consumer.rabbitmq_client, redis_client=watermark_cache_consumer.redis_client
    )
    dead_letter_routing_key = f"dead-{uuid.uuid4().hex[:8]}"
    await declare_dead_letter_queue(
        watermark_cache_consumer.rabbitmq_client, queue_name=queue_name, routing_key=dead_letter_routing_key
    )
    await consumer.consume(
        queue_name=queue_name,
        routing_keys=["entitlement.changed"],
        handler=spy_handler,
        queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=dead_letter_routing_key),
    )

    publisher = EventPublisher(watermark_cache_consumer.rabbitmq_client)
    event = EntitlementChangedEvent(
        user_id=user_id, plan_id=str(uuid.uuid4()), subscription_active=True,
        watermark=WatermarkConfig(enabled=True, type="text", text="Powered by Sendlo", position="footer"),
    )
    await publisher.publish(event)
    await asyncio.sleep(0.5)

    assert len(received) == 1
    cached = await watermark_cache_consumer.redis_client.get_json(watermark_cache_key(user_id))
    assert cached["subscription_active"] is True
    assert cached["watermark"]["text"] == "Powered by Sendlo"


@pytest.mark.asyncio
async def test_entitlement_changed_reaches_both_independent_consumers():
    """Part 10 / Test Coverage: `entitlement.changed` is the one multi-
    consumer event from the original EventBus audit where NEITHER
    consumer has DB-level idempotency (both are pure Redis overwrites) -
    and it's exactly what Follow Gate's entitlement propagation depends
    on. This proves Phase 1 (queue-scoped idempotency, so two independent
    queues both process the same event) and Phase 2 (the new `features`
    field) work together for this specific event, end to end against real
    RabbitMQ/Redis. automation-service's own `capability_cache_consumer`
    can't be imported from this process (separate service) - a second,
    independent `EventConsumer` on its own queue stands in for it, exactly
    proving the property that matters: a different queue bound to the same
    routing key is NOT blocked by the real consumer having claimed the
    idempotency lock first (or vice versa).
    """
    from sendlo_shared.event_bus import EventConsumer

    user_id = str(uuid.uuid4())
    real_queue = f"test-{get_settings().watermark_events_queue}-{uuid.uuid4().hex[:8]}"
    other_queue = f"test-capability-events-{uuid.uuid4().hex[:8]}"  # stands in for automation-service

    real_consumer = EventConsumer(
        watermark_cache_consumer.rabbitmq_client, redis_client=watermark_cache_consumer.redis_client
    )
    other_consumer = EventConsumer(
        watermark_cache_consumer.rabbitmq_client, redis_client=watermark_cache_consumer.redis_client
    )
    other_received = []

    async def other_handler(event):
        other_received.append(event)

    await real_consumer.consume(
        queue_name=real_queue, routing_keys=["entitlement.changed"],
        handler=watermark_cache_consumer.handle_entitlement_changed,
    )
    await other_consumer.consume(
        queue_name=other_queue, routing_keys=["entitlement.changed"], handler=other_handler
    )

    publisher = EventPublisher(watermark_cache_consumer.rabbitmq_client)
    event = EntitlementChangedEvent(
        user_id=user_id, plan_id=str(uuid.uuid4()), subscription_active=True,
        features={"workflow": {"follow_gate": True}},
    )
    await publisher.publish(event)
    await asyncio.sleep(0.5)

    # The real consumer actually processed it - not blocked by the other
    # queue's independent claim on the same event_id.
    cached = await watermark_cache_consumer.redis_client.get_json(entitlement_cache_key(user_id))
    entry = EntitlementCacheEntry.model_validate(cached)
    assert entry.features == {"workflow": {"follow_gate": True}}

    # The independent second consumer also processed it - not blocked by
    # the real consumer having claimed the lock first.
    assert len(other_received) == 1
    assert other_received[0].user_id == user_id


@pytest.mark.asyncio
async def test_duplicate_delivery_is_a_safe_overwrite_not_accumulation():
    user_id = str(uuid.uuid4())
    event = EntitlementChangedEvent(
        user_id=user_id, plan_id=str(uuid.uuid4()), subscription_active=True,
        watermark=WatermarkConfig(enabled=False),
    )

    await watermark_cache_consumer.handle_entitlement_changed(event)
    await watermark_cache_consumer.handle_entitlement_changed(event)

    cached = await watermark_cache_consumer.redis_client.get_json(watermark_cache_key(user_id))
    assert WatermarkCacheEntry.model_validate(cached).subscription_active is True


@pytest.mark.asyncio
async def test_rebuild_by_replay_recovers_from_a_flushed_cache():
    user_id = str(uuid.uuid4())
    event = EntitlementChangedEvent(
        user_id=user_id, plan_id=str(uuid.uuid4()), subscription_active=True,
        watermark=WatermarkConfig(enabled=True, text="Powered by Sendlo"),
    )

    await watermark_cache_consumer.handle_entitlement_changed(event)
    assert await watermark_cache_consumer.redis_client.get_json(watermark_cache_key(user_id)) is not None

    await watermark_cache_consumer.redis_client.client.flushdb()
    assert await watermark_cache_consumer.redis_client.get_json(watermark_cache_key(user_id)) is None

    await watermark_cache_consumer.handle_entitlement_changed(event)
    assert await watermark_cache_consumer.redis_client.get_json(watermark_cache_key(user_id)) is not None
