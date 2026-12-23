"""Tests for `ConversationMessageRepository`, run against the real
(migrated) `whatsapp` schema.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.conversation import Conversation
from app.models.enums import MessageDirection, MessageStatus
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


# ----------------------------------------------------------------------
# Outbound persistence + status progression (Phase 1C)
# ----------------------------------------------------------------------


async def _make_outbound_message(db_session, wa_message_id: str = "wamid.outbound-1") -> Conversation:
    repo = ConversationMessageRepository(db_session)
    conversation = await _make_conversation(db_session)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    message = await repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.OUTBOUND,
        wa_message_id=wa_message_id,
        message_type="text",
        text_body="a reply",
        payload={},
        occurred_at=now,
        status=MessageStatus.SENT,
        sent_at=now,
    )
    return conversation, message


async def test_outbound_message_persists_with_sent_status_not_delivered(db_session):
    """A successful send only ever means Meta accepted the message — never
    optimistically marked DELIVERED."""
    _, message = await _make_outbound_message(db_session)

    assert message.direction == MessageDirection.OUTBOUND
    assert message.status == MessageStatus.SENT
    assert message.sent_at is not None
    assert message.delivered_at is None
    assert message.read_at is None


async def test_apply_status_update_progresses_sent_to_delivered_to_read(db_session):
    repo = ConversationMessageRepository(db_session)
    _, message = await _make_outbound_message(db_session, "wamid.progression-1")

    delivered_at = datetime(2026, 1, 1, 12, 5, tzinfo=timezone.utc)
    updated = await repo.apply_status_update(
        wa_message_id="wamid.progression-1", status=MessageStatus.DELIVERED, status_timestamp=delivered_at
    )
    assert updated is not None
    assert updated.status == MessageStatus.DELIVERED
    assert updated.delivered_at == delivered_at

    read_at = datetime(2026, 1, 1, 12, 10, tzinfo=timezone.utc)
    updated = await repo.apply_status_update(
        wa_message_id="wamid.progression-1", status=MessageStatus.READ, status_timestamp=read_at
    )
    assert updated is not None
    assert updated.status == MessageStatus.READ
    assert updated.read_at == read_at


async def test_apply_status_update_rejects_an_older_status_after_a_newer_one(db_session):
    """The core ordering rule: a redelivered/out-of-order 'delivered'
    webhook arriving after 'read' was already recorded must not roll the
    status back."""
    repo = ConversationMessageRepository(db_session)
    _, message = await _make_outbound_message(db_session, "wamid.no-rewind-1")

    await repo.apply_status_update(
        wa_message_id="wamid.no-rewind-1",
        status=MessageStatus.READ,
        status_timestamp=datetime(2026, 1, 1, 12, 10, tzinfo=timezone.utc),
    )
    result = await repo.apply_status_update(
        wa_message_id="wamid.no-rewind-1",
        status=MessageStatus.DELIVERED,
        status_timestamp=datetime(2026, 1, 1, 12, 5, tzinfo=timezone.utc),
    )

    assert result is None
    current = await repo.get_by_wa_message_id("wamid.no-rewind-1")
    assert current.status == MessageStatus.READ
    assert current.delivered_at is None  # never set by the rejected update


async def test_apply_status_update_rejects_a_duplicate_status(db_session):
    """The same status redelivered (Meta webhook retry) must be a no-op,
    not an error and not a timestamp overwrite."""
    repo = ConversationMessageRepository(db_session)
    _, message = await _make_outbound_message(db_session, "wamid.dup-status-1")
    first_ts = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    later_ts = datetime(2026, 1, 1, 12, 30, tzinfo=timezone.utc)

    await repo.apply_status_update(
        wa_message_id="wamid.dup-status-1", status=MessageStatus.DELIVERED, status_timestamp=first_ts
    )
    result = await repo.apply_status_update(
        wa_message_id="wamid.dup-status-1", status=MessageStatus.DELIVERED, status_timestamp=later_ts
    )

    assert result is None
    current = await repo.get_by_wa_message_id("wamid.dup-status-1")
    assert current.delivered_at == first_ts  # unchanged by the duplicate


async def test_apply_status_update_failed_is_terminal(db_session):
    repo = ConversationMessageRepository(db_session)
    _, message = await _make_outbound_message(db_session, "wamid.terminal-1")

    await repo.apply_status_update(
        wa_message_id="wamid.terminal-1",
        status=MessageStatus.FAILED,
        status_timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
        failed_reason="Re-engagement message",
    )
    # A later "delivered" (e.g. genuinely out-of-order, or a bug upstream)
    # must never overwrite a terminal FAILED status.
    result = await repo.apply_status_update(
        wa_message_id="wamid.terminal-1",
        status=MessageStatus.DELIVERED,
        status_timestamp=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
    )

    assert result is None
    current = await repo.get_by_wa_message_id("wamid.terminal-1")
    assert current.status == MessageStatus.FAILED
    assert current.failed_reason == "Re-engagement message"


async def test_apply_status_update_can_fail_a_previously_sent_message(db_session):
    """FAILED is accepted regardless of current rank — Meta reporting a
    failure is authoritative even for a message already marked SENT."""
    repo = ConversationMessageRepository(db_session)
    _, message = await _make_outbound_message(db_session, "wamid.late-fail-1")

    result = await repo.apply_status_update(
        wa_message_id="wamid.late-fail-1",
        status=MessageStatus.FAILED,
        status_timestamp=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
        failed_reason="Recipient number not on WhatsApp",
    )

    assert result is not None
    assert result.status == MessageStatus.FAILED


async def test_apply_status_update_returns_none_for_unknown_message(db_session):
    repo = ConversationMessageRepository(db_session)

    result = await repo.apply_status_update(
        wa_message_id="wamid.never-sent",
        status=MessageStatus.DELIVERED,
        status_timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    assert result is None


# --- WA-1 (H4): early status webhooks are parked, then reconciled ---------


async def test_early_status_is_reconciled_once_the_message_is_created(db_session):
    """The exact race the audit found: a status webhook for a message that
    doesn't exist yet must not be lost — it's applied automatically the
    moment the outbound message row is created."""
    repo = ConversationMessageRepository(db_session)
    conversation = await _make_conversation(db_session)

    # The status arrives BEFORE the message row exists.
    result = await repo.apply_status_update(
        wa_message_id="wamid.early-1",
        status=MessageStatus.DELIVERED,
        status_timestamp=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
    )
    assert result is None  # parked, not lost — see module docstring

    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    message = await repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.OUTBOUND,
        wa_message_id="wamid.early-1",
        message_type="text",
        text_body="on our way",
        payload={},
        occurred_at=now,
        status=MessageStatus.SENT,
        sent_at=now,
    )

    assert message is not None
    assert message.status == MessageStatus.DELIVERED
    assert message.delivered_at == datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


async def test_multiple_early_statuses_are_reconciled_in_chronological_order(db_session):
    """sent, delivered, read all arrive before the message exists — the
    final state must be as if they'd arrived live, in order."""
    repo = ConversationMessageRepository(db_session)
    conversation = await _make_conversation(db_session)

    sent_at = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    delivered_at = datetime(2026, 1, 1, 12, 1, tzinfo=timezone.utc)
    read_at = datetime(2026, 1, 1, 12, 2, tzinfo=timezone.utc)

    # Deliberately parked out of order to prove reconciliation itself
    # sorts by status_timestamp, not insertion order.
    await repo.apply_status_update(wa_message_id="wamid.early-multi-1", status=MessageStatus.READ, status_timestamp=read_at)
    await repo.apply_status_update(wa_message_id="wamid.early-multi-1", status=MessageStatus.SENT, status_timestamp=sent_at)
    await repo.apply_status_update(
        wa_message_id="wamid.early-multi-1", status=MessageStatus.DELIVERED, status_timestamp=delivered_at
    )

    message = await repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.OUTBOUND,
        wa_message_id="wamid.early-multi-1",
        message_type="text",
        text_body="on our way",
        payload={},
        occurred_at=sent_at,
        status=MessageStatus.SENT,
        sent_at=sent_at,
    )

    assert message.status == MessageStatus.READ
    assert message.delivered_at == delivered_at
    assert message.read_at == read_at


async def test_early_read_before_delivered_still_ends_at_read_not_delivered(db_session):
    """Out-of-order Meta delivery (READ's own timestamp earlier than
    DELIVERED's) must still respect the monotonic-rank rule during
    reconciliation, exactly as it would for two live updates."""
    repo = ConversationMessageRepository(db_session)
    conversation = await _make_conversation(db_session)

    earlier = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    later = datetime(2026, 1, 1, 12, 5, tzinfo=timezone.utc)

    # READ has the EARLIER timestamp, so reconciliation applies it first.
    await repo.apply_status_update(wa_message_id="wamid.early-rank-1", status=MessageStatus.READ, status_timestamp=earlier)
    await repo.apply_status_update(
        wa_message_id="wamid.early-rank-1", status=MessageStatus.DELIVERED, status_timestamp=later
    )

    message = await repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.OUTBOUND,
        wa_message_id="wamid.early-rank-1",
        message_type="text",
        text_body="on our way",
        payload={},
        occurred_at=earlier,
        status=MessageStatus.SENT,
        sent_at=earlier,
    )

    # READ (rank 3) applied first; DELIVERED (rank 2) is then rejected as
    # not-strictly-greater — same rule `apply_status_update` already
    # enforces for two LIVE updates arriving in this order.
    assert message.status == MessageStatus.READ
    assert message.delivered_at is None


async def test_duplicate_early_status_is_parked_once_not_twice(db_session):
    """A redelivered early status (same wa_message_id, same status) must
    not create a second parked row — mirrors every other dedup guarantee in
    this codebase."""
    repo = ConversationMessageRepository(db_session)
    conversation = await _make_conversation(db_session)
    ts = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

    await repo.apply_status_update(wa_message_id="wamid.early-dup-1", status=MessageStatus.DELIVERED, status_timestamp=ts)
    await repo.apply_status_update(wa_message_id="wamid.early-dup-1", status=MessageStatus.DELIVERED, status_timestamp=ts)

    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    message = await repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.OUTBOUND,
        wa_message_id="wamid.early-dup-1",
        message_type="text",
        text_body="on our way",
        payload={},
        occurred_at=now,
        status=MessageStatus.SENT,
        sent_at=now,
    )

    assert message.status == MessageStatus.DELIVERED
    assert message.delivered_at == ts


async def test_early_failed_status_is_reconciled_with_its_reason(db_session):
    repo = ConversationMessageRepository(db_session)
    conversation = await _make_conversation(db_session)

    await repo.apply_status_update(
        wa_message_id="wamid.early-failed-1",
        status=MessageStatus.FAILED,
        status_timestamp=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
        failed_reason="Recipient number not on WhatsApp",
    )

    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    message = await repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.OUTBOUND,
        wa_message_id="wamid.early-failed-1",
        message_type="text",
        text_body="on our way",
        payload={},
        occurred_at=now,
        status=MessageStatus.SENT,
        sent_at=now,
    )

    assert message.status == MessageStatus.FAILED
    assert message.failed_reason == "Recipient number not on WhatsApp"


async def test_inbound_messages_are_not_checked_for_unmatched_statuses(db_session):
    """An early status can never apply to an INBOUND row (Meta's status
    webhooks only ever report on messages the business sent) — creating one
    for the same wa_message_id a status happens to be parked under must not
    reconcile it. Structurally shouldn't happen in practice (an inbound
    message's own id is Meta-assigned and independent of any status), but
    the reconciliation hook is explicitly gated on OUTBOUND only."""
    repo = ConversationMessageRepository(db_session)
    conversation = await _make_conversation(db_session)

    await repo.apply_status_update(
        wa_message_id="wamid.inbound-guard-1",
        status=MessageStatus.DELIVERED,
        status_timestamp=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
    )

    message = await repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        wa_message_id="wamid.inbound-guard-1",
        message_type="text",
        text_body="hi",
        payload={},
        occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    assert message.status is None


async def test_delete_for_user_removes_messages_across_all_their_conversations(db_session):
    account = await WhatsAppAccountRepository(db_session).upsert_by_phone_number_id(
        user_id=uuid.uuid4(),
        waba_id=f"waba-{uuid.uuid4().hex[:8]}",
        phone_number_id=f"phone-{uuid.uuid4().hex[:8]}",
        access_token="fake-token",
        display_phone_number=None,
        verified_name=None,
    )
    conv_repo = ConversationRepository(db_session)
    msg_repo = ConversationMessageRepository(db_session)
    conversation = await conv_repo.get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name=None
    )
    await msg_repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        wa_message_id="wamid.to-delete-1",
        message_type="text",
        text_body="hi",
        payload={},
        occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    deleted = await msg_repo.delete_for_user(account.user_id)

    assert deleted == 1
    assert await msg_repo.get_by_wa_message_id("wamid.to-delete-1") is None


async def test_delete_for_user_is_a_safe_no_op_when_nothing_to_delete(db_session):
    msg_repo = ConversationMessageRepository(db_session)
    deleted = await msg_repo.delete_for_user(uuid.uuid4())
    assert deleted == 0


async def test_count_unread_counts_all_inbound_messages_when_never_read(db_session):
    msg_repo = ConversationMessageRepository(db_session)
    conversation = await _make_conversation(db_session)
    for i in range(3):
        await msg_repo.create_if_not_duplicate(
            conversation_id=conversation.id,
            direction=MessageDirection.INBOUND,
            wa_message_id=f"wamid.unread-{i}",
            message_type="text",
            text_body="hi",
            payload={},
            occurred_at=datetime(2026, 1, 1 + i, tzinfo=timezone.utc),
        )

    assert await msg_repo.count_unread(conversation.id, since=None) == 3


async def test_count_unread_excludes_messages_at_or_before_since(db_session):
    msg_repo = ConversationMessageRepository(db_session)
    conversation = await _make_conversation(db_session)
    since = datetime(2026, 1, 2, tzinfo=timezone.utc)
    before = await msg_repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        wa_message_id="wamid.before-read",
        message_type="text",
        text_body="old",
        payload={},
        occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    before.created_at = before.occurred_at  # arrived when it was written
    await msg_repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        wa_message_id="wamid.after-read",
        message_type="text",
        text_body="new",
        payload={},
        occurred_at=datetime(2026, 1, 3, tzinfo=timezone.utc),
    )

    assert await msg_repo.count_unread(conversation.id, since=since) == 1


async def test_count_unread_includes_an_old_message_that_arrived_after_the_conversation_was_read(db_session):
    """WA-3: held while the number was disconnected, delivered later. Nobody has seen it."""
    msg_repo = ConversationMessageRepository(db_session)
    conversation = await _make_conversation(db_session)
    late = await msg_repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        wa_message_id="wamid.late",
        message_type="text",
        text_body="written before, delivered after",
        payload={},
        occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    read_at = late.created_at - timedelta(minutes=1)
    assert await msg_repo.count_unread(conversation.id, since=read_at) == 1


async def test_count_unread_ignores_outbound_messages(db_session):
    msg_repo = ConversationMessageRepository(db_session)
    conversation = await _make_conversation(db_session)
    await msg_repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.OUTBOUND,
        wa_message_id="wamid.outbound-1",
        message_type="text",
        text_body="our reply",
        payload={},
        occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        status=MessageStatus.SENT,
        sent_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    assert await msg_repo.count_unread(conversation.id, since=None) == 0
