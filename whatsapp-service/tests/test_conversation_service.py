"""Service-layer tests for `ConversationService`, run against the real
(migrated) `whatsapp` schema. Constructs `WhatsAppMessageReceivedEvent`
directly rather than going through RabbitMQ — the consumer-level
publish-to-persistence path is covered separately in
`test_whatsapp_inbound_consumer.py`.
"""

import uuid
from datetime import datetime, timezone

import pytest

from app.models.enums import MessageDirection, MessageStatus
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.services.conversation_service import ConversationService
from sendlo_shared.event_bus import WhatsAppMessageReceivedEvent, WhatsAppMessageStatusEvent
from sendlo_shared.exceptions import ConflictException, ExternalServiceException, NotFoundException
from sendlo_shared.redis import RedisClient
from tests.fake_whatsapp_client import FakeWhatsAppClient
from tests.redis_test_utils import isolated_redis_url

pytestmark = pytest.mark.asyncio


def _make_service(db_session, whatsapp_client=None, redis_client=None) -> ConversationService:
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


def _event(*, whatsapp_account_id: str, wa_message_id: str, contact_wa_id: str = "15559998888") -> WhatsAppMessageReceivedEvent:
    return WhatsAppMessageReceivedEvent(
        whatsapp_account_id=whatsapp_account_id,
        contact_wa_id=contact_wa_id,
        contact_name="Jane Doe",
        wa_message_id=wa_message_id,
        message_type="text",
        text_body="Hi, is this available?",
        message_timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


async def test_record_inbound_message_creates_conversation_and_message(db_session):
    service = _make_service(db_session)
    account = await _make_account(db_session)
    event = _event(whatsapp_account_id=str(account.id), wa_message_id="wamid.new-1")

    message = await service.record_inbound_message(event)

    assert message is not None
    assert message.wa_message_id == "wamid.new-1"
    assert message.text_body == "Hi, is this available?"

    conversation = await ConversationRepository(db_session).get_by_id(message.conversation_id)
    assert conversation.user_id == account.user_id
    assert conversation.whatsapp_account_id == account.id
    assert conversation.contact_wa_id == "15559998888"
    assert conversation.contact_name == "Jane Doe"
    assert conversation.last_message_at == event.message_timestamp


async def test_second_message_from_same_contact_reuses_the_conversation(db_session):
    service = _make_service(db_session)
    account = await _make_account(db_session)

    first = await service.record_inbound_message(_event(whatsapp_account_id=str(account.id), wa_message_id="wamid.a"))
    second = await service.record_inbound_message(
        _event(whatsapp_account_id=str(account.id), wa_message_id="wamid.b")
    )

    assert first.conversation_id == second.conversation_id


async def test_duplicate_wa_message_id_is_a_safe_no_op(db_session):
    service = _make_service(db_session)
    account = await _make_account(db_session)
    event = _event(whatsapp_account_id=str(account.id), wa_message_id="wamid.retry-1")

    first = await service.record_inbound_message(event)
    second = await service.record_inbound_message(event)

    assert first is not None
    assert second is None

    messages = await ConversationMessageRepository(db_session).list_for_conversation(first.conversation_id)
    assert len(messages) == 1


async def test_unknown_whatsapp_account_id_is_logged_and_dropped_not_raised(db_session):
    """A consumer must never crash the whole consume loop over one event
    referencing an account it can't find — logged loudly, dropped safely."""
    service = _make_service(db_session)
    event = _event(whatsapp_account_id=str(uuid.uuid4()), wa_message_id="wamid.orphan-1")

    result = await service.record_inbound_message(event)

    assert result is None


# ----------------------------------------------------------------------
# apply_status_update (Phase 1C)
# ----------------------------------------------------------------------


def _status_event(*, whatsapp_account_id: str, wa_message_id: str, status: str, failed_reason=None) -> WhatsAppMessageStatusEvent:
    return WhatsAppMessageStatusEvent(
        whatsapp_account_id=whatsapp_account_id,
        wa_message_id=wa_message_id,
        status=status,
        status_timestamp=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
        failed_reason=failed_reason,
    )


async def test_apply_status_update_updates_an_existing_outbound_message(db_session):
    service = _make_service(db_session)
    account = await _make_account(db_session)
    conversation = await ConversationRepository(db_session).get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name=None
    )
    await ConversationMessageRepository(db_session).create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.OUTBOUND,
        wa_message_id="wamid.status-target-1",
        message_type="text",
        text_body="reply",
        payload={},
        occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        status=MessageStatus.SENT,
        sent_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    event = _status_event(whatsapp_account_id=str(account.id), wa_message_id="wamid.status-target-1", status="delivered")
    updated = await service.apply_status_update(event)

    assert updated is not None
    assert updated.status == MessageStatus.DELIVERED


async def test_apply_status_update_for_unknown_message_is_a_safe_no_op(db_session):
    service = _make_service(db_session)
    account = await _make_account(db_session)
    event = _status_event(whatsapp_account_id=str(account.id), wa_message_id="wamid.never-sent", status="sent")

    result = await service.apply_status_update(event)

    assert result is None


async def test_apply_status_update_unrecognized_status_value_is_dropped_not_raised(db_session):
    service = _make_service(db_session)
    account = await _make_account(db_session)
    event = _status_event(whatsapp_account_id=str(account.id), wa_message_id="wamid.x", status="some_future_status")

    result = await service.apply_status_update(event)

    assert result is None


# ----------------------------------------------------------------------
# send_reply (Phase 1C) — ownership, idempotency, persistence
# ----------------------------------------------------------------------


async def _make_conversation_for(db_session, account):
    return await ConversationRepository(db_session).get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name="Jane"
    )


async def test_send_reply_persists_outbound_message_with_sent_status(db_session):
    redis_client = RedisClient(isolated_redis_url())
    await redis_client.client.flushdb()
    fake_client = FakeWhatsAppClient()
    service = _make_service(db_session, whatsapp_client=fake_client, redis_client=redis_client)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)

    message = await service.send_reply(
        user_id=account.user_id, conversation_id=conversation.id, text="On our way!", idempotency_key="key-1"
    )

    assert message.text_body == "On our way!"
    assert message.status == MessageStatus.SENT
    assert message.wa_message_id.startswith("wamid.fake-")
    assert len(fake_client.send_text_message_calls) == 1
    assert fake_client.send_text_message_calls[0]["to"] == "15559998888"
    await redis_client.close()


async def test_send_reply_rejects_a_conversation_owned_by_another_user(db_session):
    redis_client = RedisClient(isolated_redis_url())
    await redis_client.client.flushdb()
    service = _make_service(db_session, whatsapp_client=FakeWhatsAppClient(), redis_client=redis_client)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)

    with pytest.raises(NotFoundException):
        await service.send_reply(
            user_id=uuid.uuid4(), conversation_id=conversation.id, text="hi", idempotency_key="key-2"
        )
    await redis_client.close()


async def test_send_reply_rejects_a_nonexistent_conversation(db_session):
    redis_client = RedisClient(isolated_redis_url())
    await redis_client.client.flushdb()
    service = _make_service(db_session, whatsapp_client=FakeWhatsAppClient(), redis_client=redis_client)

    with pytest.raises(NotFoundException):
        await service.send_reply(
            user_id=uuid.uuid4(), conversation_id=uuid.uuid4(), text="hi", idempotency_key="key-3"
        )
    await redis_client.close()


async def test_send_reply_retry_with_same_idempotency_key_does_not_send_twice(db_session):
    redis_client = RedisClient(isolated_redis_url())
    await redis_client.client.flushdb()
    fake_client = FakeWhatsAppClient()
    service = _make_service(db_session, whatsapp_client=fake_client, redis_client=redis_client)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)

    first = await service.send_reply(
        user_id=account.user_id, conversation_id=conversation.id, text="hi", idempotency_key="same-key"
    )
    second = await service.send_reply(
        user_id=account.user_id, conversation_id=conversation.id, text="hi", idempotency_key="same-key"
    )

    assert first.id == second.id
    assert len(fake_client.send_text_message_calls) == 1  # Meta called exactly once, not twice
    await redis_client.close()


async def test_send_reply_different_idempotency_keys_send_independently(db_session):
    redis_client = RedisClient(isolated_redis_url())
    await redis_client.client.flushdb()
    fake_client = FakeWhatsAppClient()
    service = _make_service(db_session, whatsapp_client=fake_client, redis_client=redis_client)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)

    first = await service.send_reply(
        user_id=account.user_id, conversation_id=conversation.id, text="hi", idempotency_key="key-a"
    )
    second = await service.send_reply(
        user_id=account.user_id, conversation_id=conversation.id, text="hello again", idempotency_key="key-b"
    )

    assert first.id != second.id
    assert len(fake_client.send_text_message_calls) == 2
    await redis_client.close()


async def test_send_reply_propagates_meta_failure_without_persisting_a_message(db_session):
    redis_client = RedisClient(isolated_redis_url())
    await redis_client.client.flushdb()
    fake_client = FakeWhatsAppClient(should_fail_send=True)
    service = _make_service(db_session, whatsapp_client=fake_client, redis_client=redis_client)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)

    with pytest.raises(ExternalServiceException):
        await service.send_reply(
            user_id=account.user_id, conversation_id=conversation.id, text="hi", idempotency_key="key-fail"
        )

    messages = await ConversationMessageRepository(db_session).list_for_conversation(conversation.id)
    assert messages == []
    await redis_client.close()


async def test_send_reply_rejects_a_concurrent_send_with_the_same_idempotency_key(db_session):
    """Simulates a second concurrent request racing the first (rather than
    a sequential retry) — the lock, not just the response cache, is what
    prevents two simultaneous Meta calls for the same key."""
    redis_client = RedisClient(isolated_redis_url())
    await redis_client.client.flushdb()
    service = _make_service(db_session, whatsapp_client=FakeWhatsAppClient(), redis_client=redis_client)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)

    lock_key = f"whatsapp_send:lock:{account.user_id}:racing-key"
    await redis_client.acquire_idempotency_lock(lock_key, ttl_seconds=30)

    with pytest.raises(ConflictException):
        await service.send_reply(
            user_id=account.user_id, conversation_id=conversation.id, text="hi", idempotency_key="racing-key"
        )

    await redis_client.release_idempotency_lock(lock_key)
    await redis_client.close()


async def test_send_reply_updates_conversation_last_message_at(db_session):
    redis_client = RedisClient(isolated_redis_url())
    await redis_client.client.flushdb()
    service = _make_service(db_session, whatsapp_client=FakeWhatsAppClient(), redis_client=redis_client)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)
    assert conversation.last_message_at is None

    await service.send_reply(
        user_id=account.user_id, conversation_id=conversation.id, text="hi", idempotency_key="key-touch"
    )

    refreshed = await ConversationRepository(db_session).get_by_id(conversation.id)
    assert refreshed.last_message_at is not None
    await redis_client.close()


# ----------------------------------------------------------------------
# list_conversations / list_messages (Phase 1C — inbox pagination)
# ----------------------------------------------------------------------


async def test_list_conversations_paginates_and_scopes_to_user(db_session):
    service = _make_service(db_session)
    account_a = await _make_account(db_session)
    account_b = await _make_account(db_session)
    conv_repo = ConversationRepository(db_session)
    conv_a1 = await conv_repo.get_or_create(
        user_id=account_a.user_id, whatsapp_account_id=account_a.id, contact_wa_id="15551110000", contact_name=None
    )
    await conv_repo.touch_last_message_at(conv_a1, occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    await conv_repo.get_or_create(
        user_id=account_b.user_id, whatsapp_account_id=account_b.id, contact_wa_id="15552220000", contact_name=None
    )

    items, total = await service.list_conversations(user_id=account_a.user_id, offset=0, limit=20)

    assert total == 1
    assert [c.id for c in items] == [conv_a1.id]


async def test_list_messages_returns_404_for_conversation_owned_by_another_user(db_session):
    service = _make_service(db_session)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)

    with pytest.raises(NotFoundException):
        await service.list_messages(user_id=uuid.uuid4(), conversation_id=conversation.id, offset=0, limit=20)


async def test_list_messages_paginates_within_a_conversation(db_session):
    service = _make_service(db_session)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)
    messages_repo = ConversationMessageRepository(db_session)
    for i in range(3):
        await messages_repo.create_if_not_duplicate(
            conversation_id=conversation.id,
            direction=MessageDirection.INBOUND,
            wa_message_id=f"wamid.page-{i}",
            message_type="text",
            text_body=str(i),
            payload={},
            occurred_at=datetime(2026, 1, 1 + i, tzinfo=timezone.utc),
        )

    items, total = await service.list_messages(user_id=account.user_id, conversation_id=conversation.id, offset=0, limit=2)

    assert total == 3
    assert len(items) == 2
