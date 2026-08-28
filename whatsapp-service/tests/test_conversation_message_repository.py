"""Tests for `ConversationMessageRepository`, run against the real
(migrated) `whatsapp` schema.
"""

import uuid
from datetime import datetime, timezone

import pytest

from app.models.conversation import Conversation
from app.models.enums import MessageDirection
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository

pytestmark = pytest.mark.asyncio


async def _make_conversation(db_session) -> Conversation:
    account = await WhatsAppAccountRepository(db_session).upsert_by_phone_number_id(
        user_id=uuid.uuid4(),
        waba_id=f"waba-{uuid.uuid4().hex[:8]}",
        phone_number_id=f"phone-{uuid.uuid4().hex[:8]}",
        access_token="fake-token",
        display_phone_number=None,
        verified_name=None,
    )
    return await ConversationRepository(db_session).get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name=None
    )


async def test_create_if_not_duplicate_persists_a_new_message(db_session):
    repo = ConversationMessageRepository(db_session)
    conversation = await _make_conversation(db_session)
    occurred_at = datetime(2026, 1, 1, tzinfo=timezone.utc)

    message = await repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        wa_message_id="wamid.unique-1",
        message_type="text",
        text_body="hello",
        payload={"wa_message_id": "wamid.unique-1"},
        occurred_at=occurred_at,
    )

    assert message is not None
    assert message.conversation_id == conversation.id
    assert message.direction == MessageDirection.INBOUND
    assert message.wa_message_id == "wamid.unique-1"
    assert message.text_body == "hello"
    assert message.occurred_at == occurred_at


async def test_create_if_not_duplicate_returns_none_for_a_repeated_wa_message_id(db_session):
    """The hard idempotency guarantee: a Meta webhook retry (or a
    redelivered RabbitMQ event with a fresh event_id) must never create a
    second row for the same `wa_message_id`."""
    repo = ConversationMessageRepository(db_session)
    conversation = await _make_conversation(db_session)
    occurred_at = datetime(2026, 1, 1, tzinfo=timezone.utc)

    first = await repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        wa_message_id="wamid.dup-1",
        message_type="text",
        text_body="hello",
        payload={},
        occurred_at=occurred_at,
    )
    second = await repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        wa_message_id="wamid.dup-1",
        message_type="text",
        text_body="hello again",
        payload={},
        occurred_at=occurred_at,
    )

    assert first is not None
    assert second is None

    stored = await repo.get_by_wa_message_id("wamid.dup-1")
    assert stored.text_body == "hello"  # the first insert's content, unchanged


async def test_create_if_not_duplicate_does_not_roll_back_a_prior_flush_in_the_same_transaction(db_session):
    """The SAVEPOINT-scoped insert must isolate just this failure — a
    conversation row already flushed earlier in the same transaction (the
    real call shape from `ConversationService.record_inbound_message`)
    must survive a duplicate-message insert failing right after it."""
    repo = ConversationMessageRepository(db_session)
    conversation = await _make_conversation(db_session)
    occurred_at = datetime(2026, 1, 1, tzinfo=timezone.utc)

    await repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        wa_message_id="wamid.savepoint-1",
        message_type="text",
        text_body="hello",
        payload={},
        occurred_at=occurred_at,
    )
    result = await repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        wa_message_id="wamid.savepoint-1",
        message_type="text",
        text_body="hello",
        payload={},
        occurred_at=occurred_at,
    )

    assert result is None
    # The conversation row (flushed before either message insert) must
    # still be visible/usable in this same session/transaction.
    still_there = await db_session.get(Conversation, conversation.id)
    assert still_there is not None


async def test_list_for_conversation_orders_by_occurred_at(db_session):
    repo = ConversationMessageRepository(db_session)
    conversation = await _make_conversation(db_session)

    await repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        wa_message_id="wamid.second",
        message_type="text",
        text_body="second",
        payload={},
        occurred_at=datetime(2026, 1, 1, 12, 5, tzinfo=timezone.utc),
    )
    await repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        wa_message_id="wamid.first",
        message_type="text",
        text_body="first",
        payload={},
        occurred_at=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
    )

    messages = await repo.list_for_conversation(conversation.id)

    assert [m.wa_message_id for m in messages] == ["wamid.first", "wamid.second"]


async def test_non_text_message_persists_with_null_text_body(db_session):
    repo = ConversationMessageRepository(db_session)
    conversation = await _make_conversation(db_session)

    message = await repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        wa_message_id="wamid.image-1",
        message_type="image",
        text_body=None,
        payload={"type": "image"},
        occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    assert message is not None
    assert message.message_type == "image"
    assert message.text_body is None
