"""Service-layer tests for `ConversationService`, run against the real
(migrated) `whatsapp` schema. Constructs `WhatsAppMessageReceivedEvent`
directly rather than going through RabbitMQ — the consumer-level
publish-to-persistence path is covered separately in
`test_whatsapp_inbound_consumer.py`.
"""

import uuid
from datetime import datetime, timezone

import pytest

from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.services.conversation_service import ConversationService
from sendlo_shared.event_bus import WhatsAppMessageReceivedEvent

pytestmark = pytest.mark.asyncio


def _make_service(db_session) -> ConversationService:
    return ConversationService(
        accounts_repo=WhatsAppAccountRepository(db_session),
        conversations_repo=ConversationRepository(db_session),
        messages_repo=ConversationMessageRepository(db_session),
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
