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


# ----------------------------------------------------------------------
# Inbox pagination + deletion saga (Phase 1C)
# ----------------------------------------------------------------------


async def test_list_for_user_orders_by_last_message_at_desc(db_session):
    repo = ConversationRepository(db_session)
    account = await _make_account(db_session)

    older = await repo.get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15551110000", contact_name=None
    )
    newer = await repo.get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15552220000", contact_name=None
    )
    await repo.touch_last_message_at(older, occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    await repo.touch_last_message_at(newer, occurred_at=datetime(2026, 1, 2, tzinfo=timezone.utc))

    items = await repo.list_for_user(account.user_id, offset=0, limit=20)

    assert [c.id for c in items] == [newer.id, older.id]


async def test_list_for_user_only_returns_that_users_conversations(db_session):
    repo = ConversationRepository(db_session)
    account_a = await _make_account(db_session)
    account_b = await _make_account(db_session)

    conv_a = await repo.get_or_create(
        user_id=account_a.user_id, whatsapp_account_id=account_a.id, contact_wa_id="15551110000", contact_name=None
    )
    await repo.get_or_create(
        user_id=account_b.user_id, whatsapp_account_id=account_b.id, contact_wa_id="15552220000", contact_name=None
    )

    items = await repo.list_for_user(account_a.user_id, offset=0, limit=20)

    assert [c.id for c in items] == [conv_a.id]


async def test_list_for_user_pagination(db_session):
    repo = ConversationRepository(db_session)
    account = await _make_account(db_session)
    for i in range(3):
        conversation = await repo.get_or_create(
            user_id=account.user_id,
            whatsapp_account_id=account.id,
            contact_wa_id=f"1555111000{i}",
            contact_name=None,
        )
        await repo.touch_last_message_at(conversation, occurred_at=datetime(2026, 1, 1 + i, tzinfo=timezone.utc))

    total = await repo.count_for_user(account.user_id)
    first_page = await repo.list_for_user(account.user_id, offset=0, limit=2)
    second_page = await repo.list_for_user(account.user_id, offset=2, limit=2)

    assert total == 3
    assert len(first_page) == 2
    assert len(second_page) == 1


async def test_delete_for_user_removes_all_their_conversations(db_session):
    repo = ConversationRepository(db_session)
    account = await _make_account(db_session)
    await repo.get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name=None
    )

    deleted = await repo.delete_for_user(account.user_id)

    assert deleted == 1
    assert await repo.count_for_user(account.user_id) == 0


async def test_delete_for_user_is_a_safe_no_op_when_nothing_to_delete(db_session):
    repo = ConversationRepository(db_session)
    deleted = await repo.delete_for_user(uuid.uuid4())
    assert deleted == 0


async def test_mark_read_sets_last_read_at(db_session):
    repo = ConversationRepository(db_session)
    account = await _make_account(db_session)
    conversation = await repo.get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name=None
    )
    assert conversation.last_read_at is None

    read_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    await repo.mark_read(conversation, read_at=read_at)

    assert conversation.last_read_at == read_at


async def test_mark_read_never_rewinds_to_an_earlier_timestamp(db_session):
    """Same monotonic discipline as `touch_last_message_at` — a stale/
    out-of-order mark-read call must never move `last_read_at` backwards,
    e.g. two tabs for the same user racing each other."""
    repo = ConversationRepository(db_session)
    account = await _make_account(db_session)
    conversation = await repo.get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name=None
    )
    later = datetime(2026, 1, 2, tzinfo=timezone.utc)
    earlier = datetime(2026, 1, 1, tzinfo=timezone.utc)

    await repo.mark_read(conversation, read_at=later)
    await repo.mark_read(conversation, read_at=earlier)

    assert conversation.last_read_at == later
