"""Tests for `ConversationRepository`, run against the real (migrated)
`whatsapp` schema.

`Conversation.whatsapp_account_id` has a real foreign key to
`whatsapp_accounts.id`, so every test creates a real `WhatsAppAccount` row
first via `WhatsAppAccountRepository` rather than passing an arbitrary UUID.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.whatsapp_account import WhatsAppAccount
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository

pytestmark = pytest.mark.asyncio


async def _make_account(db_session, *, user_id: uuid.UUID | None = None) -> WhatsAppAccount:
    return await WhatsAppAccountRepository(db_session).upsert_by_phone_number_id(
        user_id=user_id or uuid.uuid4(),
        waba_id=f"waba-{uuid.uuid4().hex[:8]}",
        phone_number_id=f"phone-{uuid.uuid4().hex[:8]}",
        access_token="fake-token",
        display_phone_number="+1 555-010-0000",
        verified_name="Fake Business",
    )


async def test_get_or_create_creates_a_new_conversation(db_session):
    repo = ConversationRepository(db_session)
    account = await _make_account(db_session)

    conversation = await repo.get_or_create(
        user_id=account.user_id,
        whatsapp_account_id=account.id,
        contact_wa_id="15559998888",
        contact_name="Jane Doe",
    )

    assert conversation.user_id == account.user_id
    assert conversation.whatsapp_account_id == account.id
    assert conversation.contact_wa_id == "15559998888"
    assert conversation.contact_name == "Jane Doe"


async def test_get_or_create_returns_the_same_conversation_for_the_same_contact(db_session):
    repo = ConversationRepository(db_session)
    account = await _make_account(db_session)

    first = await repo.get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name="Jane"
    )
    second = await repo.get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name="Jane"
    )

    assert first.id == second.id


async def test_get_or_create_refreshes_contact_name_when_a_new_one_is_supplied(db_session):
    repo = ConversationRepository(db_session)
    account = await _make_account(db_session)

    first = await repo.get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name="Jane"
    )
    second = await repo.get_or_create(
        user_id=account.user_id,
        whatsapp_account_id=account.id,
        contact_wa_id="15559998888",
        contact_name="Jane Doe",
    )

    assert second.id == first.id
    assert second.contact_name == "Jane Doe"


async def test_get_or_create_does_not_null_out_contact_name_when_none_supplied(db_session):
    repo = ConversationRepository(db_session)
    account = await _make_account(db_session)

    await repo.get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name="Jane"
    )
    second = await repo.get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name=None
    )

    assert second.contact_name == "Jane"


async def test_different_contacts_on_the_same_account_get_different_conversations(db_session):
    repo = ConversationRepository(db_session)
    account = await _make_account(db_session)

    first = await repo.get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name=None
    )
    second = await repo.get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15551112222", contact_name=None
    )

    assert first.id != second.id


async def test_touch_last_message_at_advances_forward(db_session):
    repo = ConversationRepository(db_session)
    account = await _make_account(db_session)
    conversation = await repo.get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name=None
    )
    earlier = datetime(2026, 1, 1, tzinfo=timezone.utc)
    later = earlier + timedelta(minutes=5)

    await repo.touch_last_message_at(conversation, occurred_at=earlier)
    assert conversation.last_message_at == earlier

    await repo.touch_last_message_at(conversation, occurred_at=later)
    assert conversation.last_message_at == later


async def test_touch_last_message_at_never_rewinds(db_session):
    """An out-of-order/redelivered older message must not roll back
    `last_message_at` past a more recent one already recorded."""
    repo = ConversationRepository(db_session)
    account = await _make_account(db_session)
    conversation = await repo.get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name=None
    )
    later = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    earlier = later - timedelta(minutes=5)

    await repo.touch_last_message_at(conversation, occurred_at=later)
    await repo.touch_last_message_at(conversation, occurred_at=earlier)

    assert conversation.last_message_at == later
