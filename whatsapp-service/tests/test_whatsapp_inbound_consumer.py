"""End-to-end tests for the WhatsApp inbound consumer worker, against real
RabbitMQ, real Postgres, and an isolated Redis DB index (never the live
Redis keyspace — see `tests/redis_test_utils.py`, the pattern Phase 0C
established after finding a live-Redis-flush risk in an equivalent
consumer test elsewhere in this codebase).
"""

import asyncio
import json
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import MessageDirection, MessageStatus
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.services.realtime_publisher import user_channel
from app.workers import whatsapp_inbound_consumer
from sendlo_shared.event_bus import (
    EventConsumer,
    EventPublisher,
    WhatsAppMessageReceivedEvent,
    WhatsAppMessageStatusEvent,
)
from sendlo_shared.rabbitmq import RabbitMQClient
from sendlo_shared.redis import RedisClient
from tests.redis_test_utils import isolated_redis_url

RABBITMQ_URL = get_settings().rabbitmq_url


@pytest_asyncio.fixture(autouse=True)
async def _fresh_worker_connections():
    """Same cross-test-event-loop reasoning as every other consumer test in
    this codebase: module-level singleton connections must be rebuilt per
    test, and `event_consumer` (built from `redis_client` at import time)
    must be rebuilt too so its own idempotency checks land on the isolated
    DB index, not whatever `redis_client` was live at import time.
    """
    whatsapp_inbound_consumer.redis_client = RedisClient(isolated_redis_url())
    await whatsapp_inbound_consumer.rabbitmq_client.connect()
    whatsapp_inbound_consumer.event_consumer = EventConsumer(
        whatsapp_inbound_consumer.rabbitmq_client, redis_client=whatsapp_inbound_consumer.redis_client
    )
    yield
    await whatsapp_inbound_consumer.rabbitmq_client.close()
    await whatsapp_inbound_consumer.redis_client.close()
    await database.dispose()


async def _make_account():
    async with database.session_scope() as session:
        account = await WhatsAppAccountRepository(session).upsert_by_phone_number_id(
            user_id=uuid.uuid4(),
            waba_id=f"waba-{uuid.uuid4().hex[:8]}",
            phone_number_id=f"phone-{uuid.uuid4().hex[:8]}",
            access_token="fake-token",
            display_phone_number=None,
            verified_name=None,
        )
        return account.id


def _event(*, whatsapp_account_id: str, wa_message_id: str) -> WhatsAppMessageReceivedEvent:
    return WhatsAppMessageReceivedEvent(
        whatsapp_account_id=whatsapp_account_id,
        contact_wa_id="15559998888",
        contact_name="Jane Doe",
        wa_message_id=wa_message_id,
        message_type="text",
        text_body="hello",
        message_timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


@pytest.mark.asyncio
async def test_published_event_is_consumed_and_persisted():
    account_id = await _make_account()
    wa_message_id = f"wamid-{uuid.uuid4().hex[:8]}"

    queue_name = f"test-whatsapp-inbound-{uuid.uuid4().hex[:8]}"
    await whatsapp_inbound_consumer.event_consumer.consume(
        queue_name=queue_name,
        routing_keys=["whatsapp_message.received"],
        handler=whatsapp_inbound_consumer.handle_whatsapp_message_received,
    )

    publisher = EventPublisher(whatsapp_inbound_consumer.rabbitmq_client)
    await publisher.publish(_event(whatsapp_account_id=str(account_id), wa_message_id=wa_message_id))
    await asyncio.sleep(0.5)

    async with database.session_scope() as session:
        stored = await ConversationMessageRepository(session).get_by_wa_message_id(wa_message_id)
    assert stored is not None
    assert stored.text_body == "hello"

    async with database.session_scope() as session:
        conversation = await ConversationRepository(session).get_by_id(stored.conversation_id)
    assert conversation.contact_wa_id == "15559998888"


@pytest.mark.asyncio
async def test_consumed_event_publishes_a_realtime_notification():
    """Phase 1D wiring check: the consumer's `_make_service()` now passes
    `redis_client` through, so a message consumed off real RabbitMQ must
    also produce a realtime Pub/Sub event — not just a persisted row."""
    account_id = await _make_account()
    async with database.session_scope() as session:
        account = await WhatsAppAccountRepository(session).get_by_id(account_id)
        user_id = account.user_id
    wa_message_id = f"wamid-{uuid.uuid4().hex[:8]}"

    pubsub = whatsapp_inbound_consumer.redis_client.client.pubsub()
    await pubsub.subscribe(user_channel(user_id))
    await pubsub.get_message(timeout=2.0)  # discard subscribe confirmation

    queue_name = f"test-whatsapp-inbound-rt-{uuid.uuid4().hex[:8]}"
    await whatsapp_inbound_consumer.event_consumer.consume(
        queue_name=queue_name,
        routing_keys=["whatsapp_message.received"],
        handler=whatsapp_inbound_consumer.handle_whatsapp_message_received,
    )
    publisher = EventPublisher(whatsapp_inbound_consumer.rabbitmq_client)
    await publisher.publish(_event(whatsapp_account_id=str(account_id), wa_message_id=wa_message_id))

    created = await pubsub.get_message(ignore_subscribe_messages=True, timeout=3.0)
    assert created is not None
    payload = json.loads(created["data"])
    assert payload["event"] == "message.created"
    assert payload["data"]["wa_message_id"] == wa_message_id

    unread = await pubsub.get_message(ignore_subscribe_messages=True, timeout=3.0)
    assert unread is not None
    unread_payload = json.loads(unread["data"])
    assert unread_payload["event"] == "conversation.unread_updated"
    assert unread_payload["data"]["unread_count"] == 1

    await pubsub.unsubscribe(user_channel(user_id))
    await pubsub.aclose()


@pytest.mark.asyncio
async def test_redis_publish_failure_does_not_prevent_persistence():
    """The consumer must still persist (and ack) a message even if the
    best-effort realtime publish fails — a broken Redis must never turn
    into a stuck/redelivered RabbitMQ message or a lost WhatsApp message."""
    account_id = await _make_account()
    wa_message_id = f"wamid-{uuid.uuid4().hex[:8]}"
    whatsapp_inbound_consumer.redis_client.client.publish = AsyncMock(side_effect=ConnectionError("redis is down"))

    queue_name = f"test-whatsapp-inbound-rtfail-{uuid.uuid4().hex[:8]}"
    await whatsapp_inbound_consumer.event_consumer.consume(
        queue_name=queue_name,
        routing_keys=["whatsapp_message.received"],
        handler=whatsapp_inbound_consumer.handle_whatsapp_message_received,
    )
    publisher = EventPublisher(whatsapp_inbound_consumer.rabbitmq_client)
    await publisher.publish(_event(whatsapp_account_id=str(account_id), wa_message_id=wa_message_id))
    await asyncio.sleep(0.5)

    async with database.session_scope() as session:
        stored = await ConversationMessageRepository(session).get_by_wa_message_id(wa_message_id)
    assert stored is not None


@pytest.mark.asyncio
async def test_duplicate_delivery_does_not_create_a_second_message_row():
    """A RabbitMQ redelivery of the *same* event (same event_id) is caught
    by `EventConsumer`'s own idempotency; a redelivery under a *different*
    event_id (e.g. an outbox-worker republish after a crash) is still
    caught by the DB-level `wa_message_id` unique constraint — this test
    exercises the same-event_id path, `test_conversation_message_repository.py`
    covers the different-event_id path directly at the repository layer.
    """
    account_id = await _make_account()
    wa_message_id = f"wamid-{uuid.uuid4().hex[:8]}"

    queue_name = f"test-whatsapp-inbound-dup-{uuid.uuid4().hex[:8]}"
    await whatsapp_inbound_consumer.event_consumer.consume(
        queue_name=queue_name,
        routing_keys=["whatsapp_message.received"],
        handler=whatsapp_inbound_consumer.handle_whatsapp_message_received,
    )

    publisher = EventPublisher(whatsapp_inbound_consumer.rabbitmq_client)
    event = _event(whatsapp_account_id=str(account_id), wa_message_id=wa_message_id)
    await publisher.publish(event)
    await publisher.publish(event)  # same event_id
    await asyncio.sleep(0.5)

    async with database.session_scope() as session:
        messages = await ConversationMessageRepository(session).list_for_conversation(
            (await ConversationMessageRepository(session).get_by_wa_message_id(wa_message_id)).conversation_id
        )
    assert len(messages) == 1


@pytest.mark.asyncio
async def test_unsupported_message_type_is_persisted_not_dropped_or_crashed():
    """'Unsupported' at the parser level (image/audio/etc.) still means a
    valid, persistable message by the time it's an event — only the text
    extraction is skipped upstream. The consumer must not special-case or
    crash on `text_body=None`."""
    account_id = await _make_account()
    wa_message_id = f"wamid-{uuid.uuid4().hex[:8]}"
    event = WhatsAppMessageReceivedEvent(
        whatsapp_account_id=str(account_id),
        contact_wa_id="15559998888",
        contact_name=None,
        wa_message_id=wa_message_id,
        message_type="image",
        text_body=None,
        message_timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    await whatsapp_inbound_consumer.handle_whatsapp_message_received(event)

    async with database.session_scope() as session:
        stored = await ConversationMessageRepository(session).get_by_wa_message_id(wa_message_id)
    assert stored is not None
    assert stored.message_type == "image"
    assert stored.text_body is None


# ----------------------------------------------------------------------
# Status events (Phase 1C) — same consumer, second routing key
# ----------------------------------------------------------------------


async def _make_outbound_message(account_id, wa_message_id: str):
    async with database.session_scope() as session:
        account = await WhatsAppAccountRepository(session).get_by_id(account_id)
        conversation = await ConversationRepository(session).get_or_create(
            user_id=account.user_id, whatsapp_account_id=account_id, contact_wa_id="15559998888", contact_name=None
        )
        await ConversationMessageRepository(session).create_if_not_duplicate(
            conversation_id=conversation.id,
            direction=MessageDirection.OUTBOUND,
            wa_message_id=wa_message_id,
            message_type="text",
            text_body="reply",
            payload={},
            occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            status=MessageStatus.SENT,
            sent_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )


def _status_event(*, whatsapp_account_id: str, wa_message_id: str, status: str) -> WhatsAppMessageStatusEvent:
    return WhatsAppMessageStatusEvent(
        whatsapp_account_id=whatsapp_account_id,
        wa_message_id=wa_message_id,
        status=status,
        status_timestamp=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
    )


@pytest.mark.asyncio
async def test_status_event_is_consumed_and_applied_via_dispatch():
    """Uses `_dispatch` (not the handler directly) — proves the isinstance-
    based routing actually distinguishes the two event types on the one
    real queue `run_forever` binds both routing keys to."""
    account_id = await _make_account()
    wa_message_id = f"wamid-{uuid.uuid4().hex[:8]}"
    await _make_outbound_message(account_id, wa_message_id)

    queue_name = f"test-whatsapp-inbound-status-{uuid.uuid4().hex[:8]}"
    await whatsapp_inbound_consumer.event_consumer.consume(
        queue_name=queue_name,
        routing_keys=["whatsapp_message.received", "whatsapp_message.status_updated"],
        handler=whatsapp_inbound_consumer._dispatch,
    )

    publisher = EventPublisher(whatsapp_inbound_consumer.rabbitmq_client)
    await publisher.publish(
        _status_event(whatsapp_account_id=str(account_id), wa_message_id=wa_message_id, status="delivered")
    )
    await asyncio.sleep(0.5)

    async with database.session_scope() as session:
        stored = await ConversationMessageRepository(session).get_by_wa_message_id(wa_message_id)
    assert stored.status == MessageStatus.DELIVERED


@pytest.mark.asyncio
async def test_status_update_for_unknown_message_does_not_raise():
    account_id = await _make_account()
    event = _status_event(whatsapp_account_id=str(account_id), wa_message_id="wamid.never-persisted", status="sent")

    # Must complete without raising — a status for a message we don't have
    # yet is parked (WA-1, H4 — see `ConversationMessageRepository`'s
    # reconciliation tests for the full flow), not lost, but the consumer
    # itself still just acks normally either way; nothing here should raise.
    await whatsapp_inbound_consumer.handle_whatsapp_message_status_updated(event)


@pytest.mark.asyncio
async def test_messages_of_one_conversation_are_stored_in_order_and_others_do_not_wait(monkeypatch):
    """A backlog after a reconnection arrives up to 10 at a time; without a lock the slow first one ends last (WA-3)."""
    finished: list[str] = []

    class Service:
        async def record_inbound_message(self, event):
            await asyncio.sleep(0.2 if event.wa_message_id == "first" else 0)
            finished.append(event.wa_message_id)

    monkeypatch.setattr(whatsapp_inbound_consumer, "_make_service", lambda session: Service())
    account = str(uuid.uuid4())
    events = [_event(whatsapp_account_id=account, wa_message_id=name) for name in ("first", "second", "third")]
    other = _event(whatsapp_account_id=str(uuid.uuid4()), wa_message_id="other")
    await asyncio.gather(*map(whatsapp_inbound_consumer.handle_whatsapp_message_received, [*events, other]))
    assert finished == ["other", "first", "second", "third"]
    assert not whatsapp_inbound_consumer._conversation_locks


@pytest.mark.asyncio
async def test_a_backlog_delivered_twice_is_stored_once_and_sends_nothing():
    """Held messages are inbound only: replaying them, even twice, creates no reply and uses no send limit (WA-3)."""
    from sqlalchemy import func, select

    from app.models.conversation import Conversation
    from app.models.conversation_message import ConversationMessage
    from app.models.whatsapp_outbound_send import WhatsAppOutboundSend

    account_id = await _make_account()
    ids = [f"wamid-{uuid.uuid4().hex}" for _ in range(8)]
    for _ in range(2):
        await asyncio.gather(*(
            whatsapp_inbound_consumer.handle_whatsapp_message_received(
                _event(whatsapp_account_id=str(account_id), wa_message_id=wa_id)
            )
            for wa_id in ids
        ))
    async with database.session_scope() as session:
        (conversation_id,) = await session.scalars(
            select(Conversation.id).where(Conversation.whatsapp_account_id == account_id)
        )
        stored = await session.scalars(
            select(ConversationMessage.wa_message_id)
            .where(ConversationMessage.conversation_id == conversation_id)
            .order_by(ConversationMessage.created_at)
        )
        assert list(stored) == ids
        sends = select(func.count()).select_from(WhatsAppOutboundSend)
        assert await session.scalar(sends.where(WhatsAppOutboundSend.conversation_id == conversation_id)) == 0
    keys = [key async for key in whatsapp_inbound_consumer.redis_client.client.scan_iter(f"*{conversation_id}*")]
    assert keys == []
