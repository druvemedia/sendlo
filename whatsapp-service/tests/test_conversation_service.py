"""Service-layer tests for `ConversationService`, run against the real
(migrated) `whatsapp` schema. Constructs `WhatsAppMessageReceivedEvent`
directly rather than going through RabbitMQ — the consumer-level
publish-to-persistence path is covered separately in
`test_whatsapp_inbound_consumer.py`.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from sqlalchemy import select

from app.db.session import database
from app.models.enums import MessageDirection, MessageStatus, OutboundSendStatus
from app.models.whatsapp_outbound_send import WhatsAppOutboundSend
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.repositories.whatsapp_outbound_send_repository import WhatsAppOutboundSendRepository
from app.services.conversation_service import ConversationService
from sendlo_shared.event_bus import WhatsAppMessageReceivedEvent, WhatsAppMessageStatusEvent
from sendlo_shared.exceptions import ConflictException, ExternalServiceException, NotFoundException
from sendlo_shared.redis import RedisClient
from tests.fake_whatsapp_client import FakeWhatsAppClient
from tests.redis_test_utils import isolated_redis_url

pytestmark = pytest.mark.asyncio


def _make_service(db_session, whatsapp_client=None, redis_client=None, outbound_sends_repo=None) -> ConversationService:
    return ConversationService(
        session=db_session,
        accounts_repo=WhatsAppAccountRepository(db_session),
        conversations_repo=ConversationRepository(db_session),
        messages_repo=ConversationMessageRepository(db_session),
        whatsapp_client=whatsapp_client,
        redis_client=redis_client,
        outbound_sends_repo=outbound_sends_repo,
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
# queue_outbound_send (H3-5-B) — durable async queueing, no Meta call
# ----------------------------------------------------------------------


async def test_queue_outbound_send_creates_a_queued_row_without_a_whatsapp_client(db_session):
    """`whatsapp_client=None` is the explicit proof this path never needs
    one — `send_reply` would raise/crash without it; `queue_outbound_send`
    must not."""
    outbound_sends_repo = WhatsAppOutboundSendRepository(db_session)
    service = _make_service(db_session, whatsapp_client=None, outbound_sends_repo=outbound_sends_repo)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)

    outbound_send = await service.queue_outbound_send(
        user_id=account.user_id, conversation_id=conversation.id, text="On our way!", idempotency_key="q-key-1"
    )

    assert outbound_send.status == OutboundSendStatus.QUEUED
    assert outbound_send.conversation_id == conversation.id
    assert outbound_send.text_body == "On our way!"

    row = await outbound_sends_repo.get_by_id(outbound_send.id)
    assert row is not None
    assert row.status == OutboundSendStatus.QUEUED


async def test_queue_outbound_send_never_invokes_send_reply(db_session, monkeypatch):
    outbound_sends_repo = WhatsAppOutboundSendRepository(db_session)
    service = _make_service(db_session, whatsapp_client=None, outbound_sends_repo=outbound_sends_repo)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)

    send_reply_called = False
    real_send_reply = ConversationService.send_reply

    async def _tracking_send_reply(self, *args, **kwargs):
        nonlocal send_reply_called
        send_reply_called = True
        return await real_send_reply(self, *args, **kwargs)

    monkeypatch.setattr(ConversationService, "send_reply", _tracking_send_reply)

    await service.queue_outbound_send(
        user_id=account.user_id, conversation_id=conversation.id, text="hi", idempotency_key="q-key-2"
    )

    assert send_reply_called is False


async def test_queue_outbound_send_rejects_a_conversation_owned_by_another_user(db_session):
    outbound_sends_repo = WhatsAppOutboundSendRepository(db_session)
    service = _make_service(db_session, outbound_sends_repo=outbound_sends_repo)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)

    with pytest.raises(NotFoundException):
        await service.queue_outbound_send(
            user_id=uuid.uuid4(), conversation_id=conversation.id, text="hi", idempotency_key="q-key-3"
        )


async def test_queue_outbound_send_rejects_a_nonexistent_conversation(db_session):
    outbound_sends_repo = WhatsAppOutboundSendRepository(db_session)
    service = _make_service(db_session, outbound_sends_repo=outbound_sends_repo)

    with pytest.raises(NotFoundException):
        await service.queue_outbound_send(
            user_id=uuid.uuid4(), conversation_id=uuid.uuid4(), text="hi", idempotency_key="q-key-4"
        )


async def test_queue_outbound_send_retry_same_key_same_payload_returns_existing_row(db_session):
    outbound_sends_repo = WhatsAppOutboundSendRepository(db_session)
    service = _make_service(db_session, outbound_sends_repo=outbound_sends_repo)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)

    first = await service.queue_outbound_send(
        user_id=account.user_id, conversation_id=conversation.id, text="hi", idempotency_key="q-same-key"
    )
    second = await service.queue_outbound_send(
        user_id=account.user_id, conversation_id=conversation.id, text="hi", idempotency_key="q-same-key"
    )

    assert first.id == second.id
    assert second.status == OutboundSendStatus.QUEUED  # not mutated/restarted by the retry


async def test_queue_outbound_send_retry_same_key_different_text_raises_conflict(db_session):
    outbound_sends_repo = WhatsAppOutboundSendRepository(db_session)
    service = _make_service(db_session, outbound_sends_repo=outbound_sends_repo)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)

    await service.queue_outbound_send(
        user_id=account.user_id, conversation_id=conversation.id, text="hi", idempotency_key="q-mismatch-key"
    )

    with pytest.raises(ConflictException):
        await service.queue_outbound_send(
            user_id=account.user_id,
            conversation_id=conversation.id,
            text="a different message",
            idempotency_key="q-mismatch-key",
        )


async def test_queue_outbound_send_retry_same_key_different_conversation_raises_conflict(db_session):
    outbound_sends_repo = WhatsAppOutboundSendRepository(db_session)
    service = _make_service(db_session, outbound_sends_repo=outbound_sends_repo)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)
    other_conversation = await ConversationRepository(db_session).get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15550001111", contact_name="John"
    )

    await service.queue_outbound_send(
        user_id=account.user_id, conversation_id=conversation.id, text="hi", idempotency_key="q-conv-mismatch-key"
    )

    with pytest.raises(ConflictException):
        await service.queue_outbound_send(
            user_id=account.user_id,
            conversation_id=other_conversation.id,
            text="hi",
            idempotency_key="q-conv-mismatch-key",
        )


async def test_queue_outbound_send_different_keys_create_independent_rows(db_session):
    outbound_sends_repo = WhatsAppOutboundSendRepository(db_session)
    service = _make_service(db_session, outbound_sends_repo=outbound_sends_repo)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)

    first = await service.queue_outbound_send(
        user_id=account.user_id, conversation_id=conversation.id, text="hi", idempotency_key="q-key-a"
    )
    second = await service.queue_outbound_send(
        user_id=account.user_id, conversation_id=conversation.id, text="hello again", idempotency_key="q-key-b"
    )

    assert first.id != second.id


# ----------------------------------------------------------------------
# get_unknown_outbound_send_for_investigation (H3-6-D) — read-only lookup
# ----------------------------------------------------------------------


async def test_get_unknown_outbound_send_for_investigation_returns_the_row(db_session):
    outbound_sends_repo = WhatsAppOutboundSendRepository(db_session)
    service = _make_service(db_session, outbound_sends_repo=outbound_sends_repo)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)
    send = await outbound_sends_repo.create(
        conversation_id=conversation.id, user_id=account.user_id, idempotency_key="inv-key-1", text_body="hi"
    )
    claimed = await outbound_sends_repo.claim(send.id)
    unknown = await outbound_sends_repo.mark_unknown(claimed.id, reason="ReadTimeout")

    result = await service.get_unknown_outbound_send_for_investigation(unknown.id)

    assert result.id == send.id
    assert result.status == OutboundSendStatus.UNKNOWN


async def test_get_unknown_outbound_send_for_investigation_raises_not_found_for_non_unknown_row(db_session):
    outbound_sends_repo = WhatsAppOutboundSendRepository(db_session)
    service = _make_service(db_session, outbound_sends_repo=outbound_sends_repo)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)
    send = await outbound_sends_repo.create(
        conversation_id=conversation.id, user_id=account.user_id, idempotency_key="inv-key-2", text_body="hi"
    )

    with pytest.raises(NotFoundException):
        await service.get_unknown_outbound_send_for_investigation(send.id)  # still QUEUED


async def test_get_unknown_outbound_send_for_investigation_raises_not_found_for_missing_id(db_session):
    outbound_sends_repo = WhatsAppOutboundSendRepository(db_session)
    service = _make_service(db_session, outbound_sends_repo=outbound_sends_repo)

    with pytest.raises(NotFoundException):
        await service.get_unknown_outbound_send_for_investigation(uuid.uuid4())


# --- real-PostgreSQL concurrency: two simultaneous first-time requests ------
#
# `db_session`'s rollback-per-test transaction can't be used here — a second,
# genuinely independent session could never observe anything done through
# it. Same reasoning `test_whatsapp_outbound_send_races.py` documents; this
# mirrors its `_both`/barrier pattern exactly, calling `queue_outbound_send`
# itself (not just the repository) in each contender.


@pytest_asyncio.fixture(autouse=True)
async def _dispose_shared_database_engine_after_each_test():
    """Only the two real-Postgres concurrency tests below touch the shared
    `database` engine directly (every other test in this file uses the
    rollback-per-test `db_session` fixture's own, separate engine) — but
    pytest-asyncio hands each test function its own event loop, so a
    connection this file's concurrency tests check out must not be left
    sitting in `database`'s pool for a later test (in this file or another)
    to try to reuse on a different loop, which asyncpg rejects outright.
    Same fixture, for the identical reason, as
    `test_whatsapp_outbound_send_races.py`."""
    yield
    await database.dispose()


async def _seed_conversation_for_race() -> tuple[uuid.UUID, uuid.UUID]:
    async with database.session_scope() as session:
        account = await WhatsAppAccountRepository(session).upsert_by_phone_number_id(
            user_id=uuid.uuid4(),
            waba_id=f"waba-{uuid.uuid4().hex[:8]}",
            phone_number_id=f"phone-{uuid.uuid4().hex[:8]}",
            access_token="fake-token",
            display_phone_number=None,
            verified_name=None,
        )
        conversation = await ConversationRepository(session).get_or_create(
            user_id=account.user_id,
            whatsapp_account_id=account.id,
            contact_wa_id=f"1555{uuid.uuid4().hex[:7]}",
            contact_name=None,
        )
        return account.user_id, conversation.id


async def _queue_committed(*, user_id: uuid.UUID, conversation_id: uuid.UUID, text: str, idempotency_key: str):
    async with database.session_scope() as session:
        service = _make_service(session, outbound_sends_repo=WhatsAppOutboundSendRepository(session))
        return await service.queue_outbound_send(
            user_id=user_id, conversation_id=conversation_id, text=text, idempotency_key=idempotency_key
        )


async def test_queue_outbound_send_two_concurrent_first_requests_converge_on_one_row():
    user_id, conversation_id = await _seed_conversation_for_race()
    idempotency_key = f"race-key-{uuid.uuid4()}"
    barrier = asyncio.Barrier(2)

    async def _contender():
        await barrier.wait()
        return await _queue_committed(
            user_id=user_id, conversation_id=conversation_id, text="hi", idempotency_key=idempotency_key
        )

    a, b = await asyncio.gather(_contender(), _contender())

    assert a.id == b.id  # both requests converge on the same durable row

    async with database.session_scope() as session:
        rows = await session.execute(
            select(WhatsAppOutboundSend).where(WhatsAppOutboundSend.idempotency_key == idempotency_key)
        )
        matching = rows.scalars().all()
    assert len(matching) == 1  # exactly one row was ever inserted — no unhandled IntegrityError from the loser


async def test_queue_outbound_send_concurrent_requests_with_mismatched_payload_after_the_race_still_conflict():
    """One of two truly-simultaneous first requests wins the insert race;
    if the payload it lost against doesn't match, the loser must still
    surface a genuine conflict, not silently succeed with the winner's
    payload."""
    user_id, conversation_id = await _seed_conversation_for_race()
    idempotency_key = f"race-mismatch-key-{uuid.uuid4()}"
    barrier = asyncio.Barrier(2)

    async def _contender(text: str):
        await barrier.wait()
        return await _queue_committed(
            user_id=user_id, conversation_id=conversation_id, text=text, idempotency_key=idempotency_key
        )

    results = await asyncio.gather(
        _contender("message A"), _contender("message B"), return_exceptions=True
    )

    outcomes = [r for r in results if not isinstance(r, Exception)]
    conflicts = [r for r in results if isinstance(r, ConflictException)]
    other_errors = [r for r in results if isinstance(r, Exception) and not isinstance(r, ConflictException)]

    assert other_errors == []  # no unhandled IntegrityError or anything else
    assert len(outcomes) == 1
    assert len(conflicts) == 1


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


# --- WA-1 (H8): unread state, derivable from REST alone --------------------


async def test_get_unread_count_is_zero_for_a_conversation_with_no_messages(db_session):
    service = _make_service(db_session)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)

    assert await service.get_unread_count(conversation) == 0


async def test_get_unread_count_counts_inbound_messages_only(db_session):
    service = _make_service(db_session)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)
    messages_repo = ConversationMessageRepository(db_session)
    await messages_repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        wa_message_id="wamid.unread-in-1",
        message_type="text",
        text_body="hi",
        payload={},
        occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    await messages_repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        wa_message_id="wamid.unread-in-2",
        message_type="text",
        text_body="hi again",
        payload={},
        occurred_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
    )
    # An OUTBOUND message (our own reply) must never count as unread.
    await messages_repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.OUTBOUND,
        wa_message_id="wamid.unread-out-1",
        message_type="text",
        text_body="on our way",
        payload={},
        occurred_at=datetime(2026, 1, 3, tzinfo=timezone.utc),
        status=MessageStatus.SENT,
        sent_at=datetime(2026, 1, 3, tzinfo=timezone.utc),
    )

    assert await service.get_unread_count(conversation) == 2


async def test_get_unread_count_drops_to_zero_after_mark_read(db_session):
    service = _make_service(db_session)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)
    await ConversationMessageRepository(db_session).create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        wa_message_id="wamid.mark-read-1",
        message_type="text",
        text_body="hi",
        payload={},
        occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    assert await service.get_unread_count(conversation) == 1

    await service.mark_read(user_id=account.user_id, conversation_id=conversation.id)
    await db_session.refresh(conversation)

    assert await service.get_unread_count(conversation) == 0


async def test_get_unread_count_only_counts_messages_after_mark_read(db_session):
    """A message that arrives AFTER `mark_read` must still count — the
    unread count is derived from `last_read_at`, not from a stale snapshot."""
    service = _make_service(db_session)
    account = await _make_account(db_session)
    conversation = await _make_conversation_for(db_session, account)
    messages_repo = ConversationMessageRepository(db_session)
    await messages_repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        wa_message_id="wamid.before-read",
        message_type="text",
        text_body="hi",
        payload={},
        occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    await service.mark_read(user_id=account.user_id, conversation_id=conversation.id)
    await db_session.refresh(conversation)

    await messages_repo.create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        wa_message_id="wamid.after-read",
        message_type="text",
        text_body="still there?",
        payload={},
        # `mark_read` stamped `last_read_at` at real wall-clock "now" — this
        # message must occur strictly after that, not after the earlier
        # fixed-2026-01-01 message above (which is what made this test fail
        # against real "now" the first time this was written).
        occurred_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )

    assert await service.get_unread_count(conversation) == 1
