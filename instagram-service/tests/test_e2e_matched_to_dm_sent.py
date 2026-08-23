"""The Milestone 8 success-criteria test: publish a real
`AutomationMatchedEvent` to real RabbitMQ, let the actual
`automation_matched_consumer.handle_automation_matched` (not a stand-in)
durably record it, then run the actual `dm_delivery_worker.run_once` (Meta
itself faked — no real credentials in this environment) and verify a real
`DMSentEvent` comes out the other side — end to end, extending Milestone 7's
`test_e2e_comment_to_match.py` one hop further down the pipeline.
"""

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import DeliveryStatus
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.message_delivery_repository import MessageDeliveryRepository
from app.workers import automation_matched_consumer, dm_delivery_worker
from sendlo_shared.cache import EntitlementCacheEntry, entitlement_cache_key
from sendlo_shared.event_bus import AutomationMatchedEvent, DMSentEvent, EventConsumer, EventPublisher
from sendlo_shared.rabbitmq import RabbitMQClient
from sendlo_shared.redis import RedisClient

from tests.fake_graph_client import FakeInstagramGraphClient
from tests.redis_test_utils import isolated_redis_url

RABBITMQ_URL = "amqp://sendlo:sendlo@localhost:5672/"


@pytest_asyncio.fixture(autouse=True)
async def _fresh_worker_connections(monkeypatch):
    """Same cross-test-event-loop reasoning proven out in every prior
    milestone's worker tests: module-level singleton connections must be
    rebuilt per test, and Meta itself must be faked.
    """
    automation_matched_consumer.redis_client = RedisClient(isolated_redis_url())
    dm_delivery_worker.redis_client = RedisClient(isolated_redis_url())
    await dm_delivery_worker.redis_client.client.flushdb()
    await automation_matched_consumer.rabbitmq_client.connect()

    fake_graph_client = FakeInstagramGraphClient()
    monkeypatch.setattr(dm_delivery_worker, "graph_client", fake_graph_client)

    yield fake_graph_client

    await automation_matched_consumer.rabbitmq_client.close()
    await automation_matched_consumer.redis_client.close()
    await dm_delivery_worker.redis_client.close()
    await database.dispose()


@pytest.mark.asyncio
async def test_automation_matched_to_dm_sent_end_to_end(_fresh_worker_connections):
    fake_graph_client = _fresh_worker_connections

    # `run_once` processes *all* due PENDING rows table-wide — truncate so a
    # stray row left by another test file's real commits can't inflate
    # `processed` or leak into `fake_graph_client.sent_dms`.
    async with database.session_scope() as session:
        await session.execute(text("DELETE FROM instagram.message_deliveries"))

    # 1. A real, connected Instagram account this delivery will send through.
    instagram_user_id = f"ig-{uuid.uuid4().hex[:8]}"
    async with database.session_scope() as session:
        account = await InstagramAccountRepository(session).upsert_by_instagram_user_id(
            user_id=uuid.uuid4(),
            instagram_user_id=instagram_user_id,
            access_token="fake-ig-token",
        )
        account_id, user_id = account.id, account.user_id

    # This test is about the match-to-send pipeline, not watermarking (see
    # `test_delivery_manager_watermark.py` for that) — pre-disable so the
    # exact-message assertion below isn't affected by the free-tier-
    # default-enabled fallback a genuine cache miss would otherwise trigger.
    # `get_watermark_config` (shared-lib) reads `entitlement_cache_key`'s
    # `.features.branding.watermark` — not `watermark_cache_key`, which is
    # still written by `watermark_cache_consumer` for backward compatibility
    # but no longer read by anything (see that consumer's own module
    # docstring, which still says otherwise — stale). Writing to the wrong
    # key here previously left `entitlement_cache_key` unset, so this
    # fell through all the way to the free-tier-enabled default instead
    # of actually disabling the watermark.
    await dm_delivery_worker.redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(
            subscription_active=True, features={"branding": {"watermark": {"enabled": False}}}
        ).model_dump(mode="json"),
    )

    # 2. A real consumer bound to a real queue to observe whatever the DM
    #    delivery worker actually publishes.
    observer_rabbitmq = RabbitMQClient(RABBITMQ_URL)
    await observer_rabbitmq.connect()
    observer_redis = RedisClient(get_settings().redis_url)
    observer_consumer = EventConsumer(observer_rabbitmq, redis_client=observer_redis)

    received_dm_sent: list[DMSentEvent] = []

    async def on_dm_sent(event):
        received_dm_sent.append(event)

    observer_queue = f"test-dm-sent-observer-{uuid.uuid4().hex[:8]}"
    await observer_consumer.consume(queue_name=observer_queue, routing_keys=["dm.sent"], handler=on_dm_sent)

    # 3. A real AutomationMatchedEvent — exactly what automation-service's
    #    ActionExecutor would have published for a matched automation.
    matched_event = AutomationMatchedEvent(
        automation_id=str(uuid.uuid4()),
        user_id=str(user_id),
        instagram_account_id=str(account_id),
        comment_id=f"comment-{uuid.uuid4().hex[:8]}",
        recipient_id=f"fan-{uuid.uuid4().hex[:8]}",
        matched_keyword="guide",
        message="Hi there, here's the guide: https://sendlo.app/guide",
        link="https://sendlo.app/guide",
        dry_run=False,
        comment_created_at=datetime.now(timezone.utc),
    )

    # 4. Drive the actual consumer handler directly — this *is* the function
    #    `automation_matched_consumer.run_forever()` registers with RabbitMQ.
    #    Keeps the test deterministic while still exercising the real
    #    MessageDeliveryRepository and real Postgres.
    await automation_matched_consumer.handle_automation_matched(matched_event)

    publisher = EventPublisher(automation_matched_consumer.rabbitmq_client)
    await publisher.publish(matched_event)  # sanity: publishing itself must not raise

    async with database.session_scope() as session:
        delivery = await MessageDeliveryRepository(session).get_by_event_id(matched_event.event_id)
    assert delivery is not None
    assert delivery.status == DeliveryStatus.PENDING

    # 5. Run the actual DM delivery worker's poll loop once — this *is* the
    #    function `dm_delivery_worker.run_forever()` calls repeatedly.
    processed = await dm_delivery_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    assert processed >= 1
    async with database.session_scope() as session:
        delivery = await MessageDeliveryRepository(session).get_by_event_id(matched_event.event_id)
    assert delivery.status == DeliveryStatus.SENT
    assert delivery.meta_message_id == "fake-meta-message-id"

    assert len(fake_graph_client.sent_dms) == 1
    assert fake_graph_client.sent_dms[0]["comment_id"] == matched_event.comment_id
    assert fake_graph_client.sent_dms[0]["instagram_user_id"] == instagram_user_id
    assert fake_graph_client.sent_dms[0]["message"] == matched_event.message

    assert len(received_dm_sent) == 1
    sent_event = received_dm_sent[0]
    assert sent_event.success is True
    assert sent_event.automation_id == matched_event.automation_id
    assert sent_event.user_id == str(user_id)
    assert sent_event.instagram_account_id == str(account_id)
    assert sent_event.recipient_id == matched_event.recipient_id
    assert sent_event.delivery_id == str(delivery.id)
    assert sent_event.meta_message_id == "fake-meta-message-id"

    await observer_rabbitmq.close()
    await observer_redis.close()
