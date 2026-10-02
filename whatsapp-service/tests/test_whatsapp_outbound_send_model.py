"""Schema/model tests for `WhatsAppOutboundSend` (H3-1 — schema/state
foundation ONLY), run against the real (migrated) `whatsapp` schema.

No repository or worker exists yet for this table — these tests exercise
the ORM model and the raw constraints/indexes directly, the same way
`test_conversation_repository.py` exercises `ConversationRepository` against
real FKs. No state-transition logic is tested here because none exists yet
(see the model's own docstring); these tests verify the durable foundation
only: valid rows, the two uniqueness guarantees, FK relationships, and that
the migration actually produced the indexes the eventual worker (H3-3+)
will depend on.
"""

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.models.conversation import Conversation
from app.models.conversation_message import ConversationMessage
from app.models.enums import MessageDirection, MessageStatus, OutboundSendStatus
from app.models.whatsapp_account import WhatsAppAccount
from app.models.whatsapp_outbound_send import WhatsAppOutboundSend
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


async def _make_conversation_message(db_session, conversation: Conversation) -> ConversationMessage:
    """A real ConversationMessage row, for exercising `conversation_message_id`'s FK."""
    return await ConversationMessageRepository(db_session).create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.OUTBOUND,
        wa_message_id=f"wamid.{uuid.uuid4().hex[:12]}",
        message_type="text",
        text_body="a reply",
        payload={},
        occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        status=MessageStatus.SENT,
    )


def _new_send(*, conversation: Conversation, user_id: uuid.UUID | None = None, **overrides) -> WhatsAppOutboundSend:
    defaults = dict(
        conversation_id=conversation.id,
        user_id=user_id or conversation.user_id,
        idempotency_key=str(uuid.uuid4()),
        text_body="hello",
    )
    defaults.update(overrides)
    return WhatsAppOutboundSend(**defaults)


async def test_valid_queued_row_can_be_created(db_session):
    conversation = await _make_conversation(db_session)
    send = _new_send(conversation=conversation)

    db_session.add(send)
    await db_session.flush()

    assert send.id is not None
    assert send.status == OutboundSendStatus.QUEUED
    assert send.wa_message_id is None
    assert send.conversation_message_id is None
    assert send.attempt_count == 0
    assert send.last_error is None
    assert send.next_retry_at is None
    assert send.claimed_at is None


@pytest.mark.parametrize(
    "status", [OutboundSendStatus.QUEUED, OutboundSendStatus.SENDING, OutboundSendStatus.SENT,
               OutboundSendStatus.FAILED, OutboundSendStatus.UNKNOWN]
)
async def test_all_five_enum_states_are_valid(db_session, status):
    conversation = await _make_conversation(db_session)
    send = _new_send(conversation=conversation, status=status)

    db_session.add(send)
    await db_session.flush()

    assert send.status == status


async def test_duplicate_user_idempotency_key_is_rejected(db_session):
    conversation = await _make_conversation(db_session)
    key = str(uuid.uuid4())

    db_session.add(_new_send(conversation=conversation, idempotency_key=key))
    await db_session.flush()

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(_new_send(conversation=conversation, idempotency_key=key))
            await db_session.flush()


async def test_same_idempotency_key_different_users_is_allowed(db_session):
    """The uniqueness scope is `(user_id, idempotency_key)`, not
    `idempotency_key` alone — two different users may coincidentally
    generate the same client-side key."""
    conversation = await _make_conversation(db_session)
    key = str(uuid.uuid4())

    db_session.add(_new_send(conversation=conversation, idempotency_key=key, user_id=uuid.uuid4()))
    await db_session.flush()
    db_session.add(_new_send(conversation=conversation, idempotency_key=key, user_id=uuid.uuid4()))
    await db_session.flush()  # must not raise


async def test_duplicate_non_null_wa_message_id_is_rejected(db_session):
    conversation = await _make_conversation(db_session)
    wamid = f"wamid.{uuid.uuid4().hex[:12]}"

    db_session.add(_new_send(conversation=conversation, wa_message_id=wamid, status=OutboundSendStatus.SENT))
    await db_session.flush()

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                _new_send(conversation=conversation, wa_message_id=wamid, status=OutboundSendStatus.SENT)
            )
            await db_session.flush()


async def test_multiple_rows_with_null_wa_message_id_are_allowed(db_session):
    """The partial unique index must only constrain KNOWN wamids —
    every QUEUED/SENDING row has `wa_message_id IS NULL` and there will
    routinely be many of them at once."""
    conversation = await _make_conversation(db_session)

    db_session.add(_new_send(conversation=conversation))
    db_session.add(_new_send(conversation=conversation))
    db_session.add(_new_send(conversation=conversation))
    await db_session.flush()  # must not raise


async def test_conversation_id_foreign_key_is_enforced(db_session):
    conversation = await _make_conversation(db_session)
    send = _new_send(conversation=conversation)
    db_session.add(send)
    await db_session.flush()

    stored = await db_session.get(WhatsAppOutboundSend, send.id)
    assert stored.conversation_id == conversation.id

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(_new_send(conversation=conversation, conversation_id=uuid.uuid4()))
            await db_session.flush()


async def test_conversation_message_id_foreign_key_is_valid_and_optional(db_session):
    conversation = await _make_conversation(db_session)
    message = await _make_conversation_message(db_session, conversation)

    # Optional: a QUEUED/SENDING/FAILED/UNKNOWN row has no message yet.
    without_message = _new_send(conversation=conversation)
    db_session.add(without_message)
    await db_session.flush()
    assert without_message.conversation_message_id is None

    # Valid when set: a SENT row referencing a real ConversationMessage.
    with_message = _new_send(
        conversation=conversation,
        wa_message_id=message.wa_message_id,
        conversation_message_id=message.id,
        status=OutboundSendStatus.SENT,
    )
    db_session.add(with_message)
    await db_session.flush()
    assert with_message.conversation_message_id == message.id

    # Invalid: a nonexistent conversation_message_id must be rejected.
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(_new_send(conversation=conversation, conversation_message_id=uuid.uuid4()))
            await db_session.flush()


async def test_status_next_retry_at_index_exists(db_session):
    """The eventual worker's polling index (H3-3+) — verifies the migration
    actually created it, not just that the model declares it."""
    result = await db_session.execute(
        text(
            "SELECT indexdef FROM pg_indexes "
            "WHERE schemaname = 'whatsapp' AND indexname = 'ix_whatsapp_outbound_sends_status_next_retry_at'"
        )
    )
    row = result.first()
    assert row is not None
    assert "status" in row[0] and "next_retry_at" in row[0]


async def test_wa_message_id_partial_unique_index_exists(db_session):
    result = await db_session.execute(
        text(
            "SELECT indexdef FROM pg_indexes "
            "WHERE schemaname = 'whatsapp' AND indexname = 'uq_whatsapp_outbound_sends_wa_message_id'"
        )
    )
    row = result.first()
    assert row is not None
    assert "UNIQUE" in row[0]
    assert "wa_message_id IS NOT NULL" in row[0]


async def test_user_idempotency_key_unique_constraint_exists(db_session):
    result = await db_session.execute(
        text(
            "SELECT conname FROM pg_constraint "
            "WHERE conname = 'uq_whatsapp_outbound_sends_user_idempotency_key'"
        )
    )
    assert result.first() is not None


async def test_migration_created_the_enum_with_all_five_values(db_session):
    """Confirms the migration (not just the ORM model) actually produced
    `outbound_send_status_enum` with exactly the approved five states."""
    result = await db_session.execute(
        text(
            "SELECT e.enumlabel FROM pg_enum e "
            "JOIN pg_type t ON e.enumtypid = t.oid "
            "JOIN pg_namespace n ON t.typnamespace = n.oid "
            "WHERE n.nspname = 'whatsapp' AND t.typname = 'outbound_send_status_enum' "
            "ORDER BY e.enumsortorder"
        )
    )
    values = [row[0] for row in result.fetchall()]
    assert values == ["QUEUED", "SENDING", "SENT", "FAILED", "UNKNOWN"]
