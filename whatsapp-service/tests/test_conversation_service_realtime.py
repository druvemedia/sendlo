"""Realtime-notification tests for `ConversationService` (Phase 1D) — run
against the real (migrated) `whatsapp` schema and a real, isolated Redis DB
index (never the live keyspace, see `tests/redis_test_utils.py`).

Covers: best-effort publish after each of the four write paths, the
publish-strictly-after-commit ordering guarantee, and failure isolation
(a broken Redis publish must never fail an otherwise-successful database
write).
"""

import json
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.models.enums import MessageDirection, MessageStatus
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.services.conversation_service import ConversationService
from app.services.realtime_publisher import user_channel
from sendlo_shared.event_bus import WhatsAppMessageReceivedEvent, WhatsAppMessageStatusEvent
from sendlo_shared.redis import RedisClient
from tests.fake_whatsapp_client import FakeWhatsAppClient
from tests.redis_test_utils import isolated_redis_url

pytestmark = pytest.mark.asyncio


def _make_service(db_session, *, whatsapp_client=None, redis_client=None) -> ConversationService:
    return ConversationService(
        session=db_session,
        accounts_repo=WhatsAppAccountRepository(db_session),
        conversations_repo=ConversationRepository(db_session),
        messages_repo=ConversationMessageRepository(db_session),
        whatsapp_client=whatsapp_client,
        redis_client=redis_client,
    )


async def _make_account(db_session):
    return await WhatsAppAccountRepository(db_session).upsert_by_phone_number_id(
        user_id=uuid.uuid4(),
        waba_id=f"waba-{uuid.uuid4().hex[:8]}",
        phone_number_id=f"phone-{uuid.uuid4().hex[:8]}",
        access_token="fake-token",
        display_phone_number=None,
        verified_name=None,
    )


async def _subscribe(redis_client: RedisClient, user_id: uuid.UUID):
    pubsub = redis_client.client.pubsub()
    await pubsub.subscribe(user_channel(user_id))
    # Discard the subscribe-confirmation message itself.
    await pubsub.get_message(timeout=2.0)
    return pubsub


async def _receive_event(pubsub, *, timeout: float = 3.0) -> dict:
    message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=timeout)
    assert message is not None, "expected a realtime event but none arrived within the timeout"
    return json.loads(message["data"])


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(isolated_redis_url())
    await client.client.flushdb()
    yield client
    await client.close()


async def test_record_inbound_message_publishes_message_created_and_unread_updated(db_session, redis_client):
    account = await _make_account(db_session)
    pubsub = await _subscribe(redis_client, account.user_id)
    service = _make_service(db_session, redis_client=redis_client)
    event = WhatsAppMessageReceivedEvent(
        whatsapp_account_id=str(account.id),
        contact_wa_id="15559998888",
        contact_name="Jane Doe",
        wa_message_id="wamid.rt-1",
        message_type="text",
        text_body="hi",
        message_timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    await service.record_inbound_message(event)

    created = await _receive_event(pubsub)
    assert created["event"] == "message.created"
    assert created["data"]["wa_message_id"] == "wamid.rt-1"
    assert created["data"]["direction"] == "INBOUND"

    unread = await _receive_event(pubsub)
    assert unread["event"] == "conversation.unread_updated"
    assert unread["data"]["unread_count"] == 1

    await pubsub.aclose()


async def test_record_inbound_message_commits_strictly_before_publishing(db_session, redis_client):
    """The explicit constraint this phase must satisfy: Redis is never
    published to before the corresponding write has committed. Proven by
    call-order tracking on the session's own `commit()` and the Redis
    client's own `publish()`, rather than trusting the code's structure."""
    account = await _make_account(db_session)
    service = _make_service(db_session, redis_client=redis_client)
    event = WhatsAppMessageReceivedEvent(
        whatsapp_account_id=str(account.id),
        contact_wa_id="15559998888",
        contact_name="Jane Doe",
        wa_message_id="wamid.rt-commit-order",
        message_type="text",
        text_body="hi",
        message_timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    call_order: list[str] = []
    original_commit = db_session.commit
    original_publish = redis_client.client.publish

    async def spy_commit(*args, **kwargs):
        call_order.append("commit")
        return await original_commit(*args, **kwargs)

    async def spy_publish(*args, **kwargs):
        call_order.append("publish")
        return await original_publish(*args, **kwargs)

    db_session.commit = spy_commit
    redis_client.client.publish = spy_publish

    await service.record_inbound_message(event)

    assert "commit" in call_order and "publish" in call_order
    assert call_order.index("commit") < call_order.index("publish")


async def test_apply_status_update_publishes_message_status_updated(db_session, redis_client):
    account = await _make_account(db_session)
    service = _make_service(db_session, redis_client=redis_client)
    inbound_event = WhatsAppMessageReceivedEvent(
        whatsapp_account_id=str(account.id),
        contact_wa_id="15559998888",
        contact_name=None,
        wa_message_id="wamid.rt-status-seed",
        message_type="text",
        text_body=None,
        message_timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    # Seed an outbound-shaped row directly via the repo (status updates only
    # ever target OUTBOUND messages) rather than through send_reply, to keep
    # this test focused on apply_status_update's own publish behavior.
    conversation = await ConversationRepository(db_session).get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name=None
    )
    await ConversationMessageRepository(db_session).create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.OUTBOUND,
        wa_message_id="wamid.rt-status-1",
        message_type="text",
        text_body="our reply",
        payload={},
        occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        status=MessageStatus.SENT,
        sent_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    pubsub = await _subscribe(redis_client, account.user_id)

    status_event = WhatsAppMessageStatusEvent(
        whatsapp_account_id=str(account.id),
        wa_message_id="wamid.rt-status-1",
        status="delivered",
        status_timestamp=datetime(2026, 1, 2, tzinfo=timezone.utc),
    )
    await service.apply_status_update(status_event)

    received = await _receive_event(pubsub)
    assert received["event"] == "message.status_updated"
    assert received["data"]["wa_message_id"] == "wamid.rt-status-1"
    assert received["data"]["status"] == "DELIVERED"

    await pubsub.aclose()


async def test_send_reply_publishes_message_created(db_session, redis_client):
    account = await _make_account(db_session)
    conversation = await ConversationRepository(db_session).get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name=None
    )
    pubsub = await _subscribe(redis_client, account.user_id)
    service = _make_service(db_session, whatsapp_client=FakeWhatsAppClient(), redis_client=redis_client)

    await service.send_reply(
        user_id=account.user_id, conversation_id=conversation.id, text="On our way!", idempotency_key="rt-key-1"
    )

    received = await _receive_event(pubsub)
    assert received["event"] == "message.created"
    assert received["data"]["direction"] == "OUTBOUND"
    assert received["data"]["text_body"] == "On our way!"

    await pubsub.aclose()


async def test_mark_read_publishes_unread_updated_with_zero_count(db_session, redis_client):
    account = await _make_account(db_session)
    conversation = await ConversationRepository(db_session).get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name=None
    )
    await ConversationMessageRepository(db_session).create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        wa_message_id="wamid.rt-markread-1",
        message_type="text",
        text_body="hi",
        payload={},
        occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    pubsub = await _subscribe(redis_client, account.user_id)
    service = _make_service(db_session, redis_client=redis_client)

    unread_count = await service.mark_read(user_id=account.user_id, conversation_id=conversation.id)

    assert unread_count == 0
    received = await _receive_event(pubsub)
    assert received["event"] == "conversation.unread_updated"
    assert received["data"]["unread_count"] == 0

    await pubsub.aclose()


async def test_redis_publish_failure_never_fails_the_persisted_write(db_session, redis_client):
    """The core failure-isolation guarantee: a broken Redis publish must
    never roll back or raise out of an otherwise-successful database
    write."""
    account = await _make_account(db_session)
    service = _make_service(db_session, redis_client=redis_client)
    redis_client.client.publish = AsyncMock(side_effect=ConnectionError("redis is down"))

    event = WhatsAppMessageReceivedEvent(
        whatsapp_account_id=str(account.id),
        contact_wa_id="15559998888",
        contact_name="Jane Doe",
        wa_message_id="wamid.rt-failure-isolation",
        message_type="text",
        text_body="hi",
        message_timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    message = await service.record_inbound_message(event)

    assert message is not None
    persisted = await ConversationMessageRepository(db_session).get_by_wa_message_id("wamid.rt-failure-isolation")
    assert persisted is not None


async def test_redis_publish_failure_never_fails_send_reply(db_session, redis_client):
    account = await _make_account(db_session)
    conversation = await ConversationRepository(db_session).get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name=None
    )
    service = _make_service(db_session, whatsapp_client=FakeWhatsAppClient(), redis_client=redis_client)
    redis_client.client.publish = AsyncMock(side_effect=ConnectionError("redis is down"))

    message = await service.send_reply(
        user_id=account.user_id, conversation_id=conversation.id, text="still sends", idempotency_key="rt-key-fail"
    )

    assert message.status == MessageStatus.SENT
