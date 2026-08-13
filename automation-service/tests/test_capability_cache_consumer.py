"""End-to-end tests for the `capability_cache_consumer` worker, against real
RabbitMQ and real Redis — not mocked. This is the concrete proof of
Milestone 10's resilience story: a real event in, a real Redis key out,
duplicate delivery a safe no-op.
"""

import asyncio
import uuid

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.workers import capability_cache_consumer
from sendlo_shared.cache import (
    CapabilityCacheEntry,
    EntitlementCacheEntry,
    InstagramStatusCacheEntry,
    capability_cache_key,
    entitlement_cache_key,
    instagram_status_cache_key,
)
from sendlo_shared.event_bus import (
    CapabilityChangedEvent,
    EntitlementChangedEvent,
    EventPublisher,
    InstagramStatusChangedEvent,
)
from sendlo_shared.rabbitmq import RabbitMQClient
from sendlo_shared.redis import RedisClient

RABBITMQ_URL = "amqp://sendlo:sendlo@localhost:5672/"


@pytest_asyncio.fixture(autouse=True)
async def _fresh_worker_connections():
    """Same cross-test-event-loop reasoning as every other worker test in
    this codebase: module-level singleton connections must be rebuilt per
    test.
    """
    capability_cache_consumer.redis_client = RedisClient(get_settings().redis_url)
    await capability_cache_consumer.redis_client.client.flushdb()
    await capability_cache_consumer.rabbitmq_client.connect()
    yield
    await capability_cache_consumer.rabbitmq_client.close()
    await capability_cache_consumer.redis_client.close()


@pytest.mark.asyncio
async def test_handle_capability_changed_writes_redis_directly():
    user_id = str(uuid.uuid4())
    event = CapabilityChangedEvent(
        user_id=user_id, email_verified=True, phone_verified=True, has_credential=True
    )

    await capability_cache_consumer.handle_capability_changed(event)

    cached = await capability_cache_consumer.redis_client.get_json(capability_cache_key(user_id))
    assert CapabilityCacheEntry.model_validate(cached) == CapabilityCacheEntry(
        email_verified=True, phone_verified=True, has_credential=True
    )


@pytest.mark.asyncio
async def test_handle_instagram_status_changed_writes_redis_directly():
    user_id = str(uuid.uuid4())
    event = InstagramStatusChangedEvent(user_id=user_id, connected=True, token_expired=False)

    await capability_cache_consumer.handle_instagram_status_changed(event)

    cached = await capability_cache_consumer.redis_client.get_json(instagram_status_cache_key(user_id))
    assert InstagramStatusCacheEntry.model_validate(cached) == InstagramStatusCacheEntry(
        connected=True, token_expired=False
    )


@pytest.mark.asyncio
async def test_handle_entitlement_changed_writes_redis_directly():
    user_id = str(uuid.uuid4())
    event = EntitlementChangedEvent(
        user_id=user_id,
        plan_id=str(uuid.uuid4()),
        subscription_active=True,
        limits={"automations": 10, "automation_runs": 5000},
        features={"workflow": {"follow_gate": True}},
    )

    await capability_cache_consumer.handle_entitlement_changed(event)

    cached = await capability_cache_consumer.redis_client.get_json(entitlement_cache_key(user_id))
    entry = EntitlementCacheEntry.model_validate(cached)
    assert entry.subscription_active is True
    assert entry.limits == {"automations": 10, "automation_runs": 5000}
    assert entry.features == {"workflow": {"follow_gate": True}}


@pytest.mark.asyncio
async def test_dispatch_routes_entitlement_changed_to_its_handler():
    user_id = str(uuid.uuid4())
    event = EntitlementChangedEvent(user_id=user_id, subscription_active=True, limits={"automations": 3})

    await capability_cache_consumer._dispatch(event)

    cached = await capability_cache_consumer.redis_client.get_json(entitlement_cache_key(user_id))
    assert cached is not None


@pytest.mark.asyncio
async def test_consumer_receives_published_capability_changed_event():
    """A real `CapabilityChangedEvent` published to the shared exchange is
    actually delivered to and processed by the DLQ-bound consumer queue —
    the exact mechanism `rebuild_capability_cache.py` relies on for its
    replay-based recovery.
    """
    user_id = str(uuid.uuid4())
    queue_name = f"test-{get_settings().capability_events_queue}-{uuid.uuid4().hex[:8]}"

    from sendlo_shared.event_bus import EventConsumer
    from sendlo_shared.rabbitmq import dead_letter_queue_arguments, declare_dead_letter_queue

    received = []

    async def spy_handler(event):
        received.append(event)
        await capability_cache_consumer._dispatch(event)

    consumer = EventConsumer(
        capability_cache_consumer.rabbitmq_client, redis_client=capability_cache_consumer.redis_client
    )
    dead_letter_routing_key = f"dead-{uuid.uuid4().hex[:8]}"
    await declare_dead_letter_queue(
        capability_cache_consumer.rabbitmq_client, queue_name=queue_name, routing_key=dead_letter_routing_key
    )
    await consumer.consume(
        queue_name=queue_name,
        routing_keys=["capability.changed", "instagram_status.changed"],
        handler=spy_handler,
        queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=dead_letter_routing_key),
    )

    publisher = EventPublisher(capability_cache_consumer.rabbitmq_client)
    event = CapabilityChangedEvent(
        user_id=user_id, email_verified=True, phone_verified=True, has_credential=True
    )
    await publisher.publish(event)
    await asyncio.sleep(0.5)

    assert len(received) == 1
    cached = await capability_cache_consumer.redis_client.get_json(capability_cache_key(user_id))
    assert cached["email_verified"] is True


@pytest.mark.asyncio
async def test_duplicate_delivery_is_a_safe_overwrite_not_accumulation():
    """Events represent current state, not deltas — replaying the same
    event twice (or a manual rebuild racing a live update) must not corrupt
    anything, just overwrite with the same (or newer) value.
    """
    user_id = str(uuid.uuid4())
    event = CapabilityChangedEvent(
        user_id=user_id, email_verified=True, phone_verified=False, has_credential=False
    )

    await capability_cache_consumer.handle_capability_changed(event)
    await capability_cache_consumer.handle_capability_changed(event)

    cached = await capability_cache_consumer.redis_client.get_json(capability_cache_key(user_id))
    assert cached == {"email_verified": True, "phone_verified": False, "has_credential": False}


@pytest.mark.asyncio
async def test_rebuild_by_replay_recovers_from_a_flushed_cache():
    """The concrete resilience proof: even after Redis is completely
    flushed, replaying the same events the consumer already knows how to
    handle fully repopulates the cache — no HTTP call, no service reaching
    into another's database.
    """
    user_id = str(uuid.uuid4())
    capability_event = CapabilityChangedEvent(
        user_id=user_id, email_verified=True, phone_verified=True, has_credential=True
    )
    instagram_event = InstagramStatusChangedEvent(user_id=user_id, connected=True, token_expired=False)

    await capability_cache_consumer.handle_capability_changed(capability_event)
    await capability_cache_consumer.handle_instagram_status_changed(instagram_event)
    assert await capability_cache_consumer.redis_client.get_json(capability_cache_key(user_id)) is not None

    # Simulate total cache loss.
    await capability_cache_consumer.redis_client.client.flushdb()
    assert await capability_cache_consumer.redis_client.get_json(capability_cache_key(user_id)) is None

    # The rebuild scripts just re-publish current state; replaying that
    # through the same handlers is the entire recovery mechanism.
    await capability_cache_consumer.handle_capability_changed(capability_event)
    await capability_cache_consumer.handle_instagram_status_changed(instagram_event)

    assert await capability_cache_consumer.redis_client.get_json(capability_cache_key(user_id)) is not None
    assert await capability_cache_consumer.redis_client.get_json(instagram_status_cache_key(user_id)) is not None
