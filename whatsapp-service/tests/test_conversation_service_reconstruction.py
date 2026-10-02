"""H3-4 tests for `ConversationService.reconstruct_outbound_message`.

Run against the real (migrated) `whatsapp` schema. Most tests use the
standard rollback-per-test `db_session` fixture (no Meta call is ever
possible here — see `test_reconstruction_never_touches_meta` — so there's
no reason to reach for real committed sessions except for the one test that
genuinely needs cross-connection concurrency: `test_two_concurrent_reconstruction_attempts_...`,
which mirrors `test_whatsapp_outbound_send_races.py`'s own real-Postgres
race pattern exactly).
"""

import asyncio
import json
import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.db.session import database
from app.models.conversation_message import ConversationMessage
from app.models.enums import MessageDirection, MessageStatus, OutboundSendStatus, SendFailureCategory
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.repositories.whatsapp_outbound_send_repository import WhatsAppOutboundSendRepository
from app.services.conversation_service import ConversationService
from app.services.realtime_publisher import user_channel
from sendlo_shared.redis import RedisClient
from tests.redis_test_utils import isolated_redis_url

pytestmark = pytest.mark.asyncio


def _make_service(db_session, *, redis_client=None) -> ConversationService:
    """Deliberately never passes `whatsapp_client` — proves by construction
    (an `AttributeError` on `None.send_text_message` would surface
    immediately in ANY test below if `reconstruct_outbound_message` ever
    tried to call Meta) that reconstruction cannot resend, on top of the
    explicit test below that names this requirement directly."""
    return ConversationService(
        session=db_session,
        accounts_repo=WhatsAppAccountRepository(db_session),
        conversations_repo=ConversationRepository(db_session),
        messages_repo=ConversationMessageRepository(db_session),
        outbound_sends_repo=WhatsAppOutboundSendRepository(db_session),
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


async def _make_conversation(db_session, account):
    return await ConversationRepository(db_session).get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name=None
    )


async def _make_sent_outbound_send(db_session, conversation, *, wa_message_id: str | None = None, text_body="hello"):
    """Create -> claim -> mark_sent — a durable `SENT` row, exactly what
    the H3-3 worker leaves behind before ever calling reconstruction."""
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await repo.create(
        conversation_id=conversation.id,
        user_id=conversation.user_id,
        idempotency_key=str(uuid.uuid4()),
        text_body=text_body,
    )
    claimed = await repo.claim(send.id)
    return await repo.mark_sent(claimed.id, wa_message_id=wa_message_id or f"wamid.{uuid.uuid4().hex[:12]}")


async def _count_messages_with_wamid(db_session, wa_message_id: str) -> int:
    stmt = select(func.count()).select_from(ConversationMessage).where(
        ConversationMessage.wa_message_id == wa_message_id
    )
    return await db_session.scalar(stmt) or 0


# --- Case 1: normal successful reconstruction -------------------------------


async def test_reconstruct_creates_conversation_message_and_links_it(db_session):
    account = await _make_account(db_session)
    conversation = await _make_conversation(db_session, account)
    outbound_send = await _make_sent_outbound_send(db_session, conversation)
    service = _make_service(db_session)

    message = await service.reconstruct_outbound_message(outbound_send.id)

    assert message is not None
    assert message.wa_message_id == outbound_send.wa_message_id
    assert message.direction.value == "OUTBOUND"
    assert message.status == MessageStatus.SENT
    assert await _count_messages_with_wamid(db_session, outbound_send.wa_message_id) == 1

    relinked = await WhatsAppOutboundSendRepository(db_session).get_by_id(outbound_send.id)
    assert relinked.conversation_message_id == message.id

    refreshed_conversation = await ConversationRepository(db_session).get_by_id(conversation.id)
    assert refreshed_conversation.last_message_at == message.occurred_at


# --- Eligibility guard -------------------------------------------------------


@pytest.mark.parametrize("status", [OutboundSendStatus.QUEUED, OutboundSendStatus.SENDING])
async def test_reconstruct_returns_none_for_a_row_not_yet_sent(db_session, status):
    account = await _make_account(db_session)
    conversation = await _make_conversation(db_session, account)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await repo.create(
        conversation_id=conversation.id, user_id=conversation.user_id, idempotency_key=str(uuid.uuid4()),
        text_body="hi",
    )
    if status == OutboundSendStatus.SENDING:
        send = await repo.claim(send.id)
    service = _make_service(db_session)

    assert await service.reconstruct_outbound_message(send.id) is None


async def test_reconstruct_returns_none_for_a_failed_row(db_session):
    account = await _make_account(db_session)
    conversation = await _make_conversation(db_session, account)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await repo.create(
        conversation_id=conversation.id, user_id=conversation.user_id, idempotency_key=str(uuid.uuid4()),
        text_body="hi",
    )
    claimed = await repo.claim(send.id)
    await repo.mark_failed(claimed.id, category=SendFailureCategory.NOT_SENT, error="x")
    service = _make_service(db_session)

    assert await service.reconstruct_outbound_message(claimed.id) is None


async def test_reconstruct_returns_none_for_an_unknown_row(db_session):
    account = await _make_account(db_session)
    conversation = await _make_conversation(db_session, account)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await repo.create(
        conversation_id=conversation.id, user_id=conversation.user_id, idempotency_key=str(uuid.uuid4()),
        text_body="hi",
    )
    claimed = await repo.claim(send.id)
    await repo.mark_unknown(claimed.id, reason="x")
    service = _make_service(db_session)

    assert await service.reconstruct_outbound_message(claimed.id) is None


async def test_reconstruct_returns_none_for_a_nonexistent_row(db_session):
    service = _make_service(db_session)
    assert await service.reconstruct_outbound_message(uuid.uuid4()) is None


# --- Case 3: reconstruction executed twice ----------------------------------


async def test_reconstruct_is_idempotent_when_called_twice(db_session):
    account = await _make_account(db_session)
    conversation = await _make_conversation(db_session, account)
    outbound_send = await _make_sent_outbound_send(db_session, conversation)
    service = _make_service(db_session)

    first = await service.reconstruct_outbound_message(outbound_send.id)
    second = await service.reconstruct_outbound_message(outbound_send.id)

    assert first.id == second.id
    assert await _count_messages_with_wamid(db_session, outbound_send.wa_message_id) == 1


# --- Case 5: a ConversationMessage with this wamid already exists ----------


async def test_reconstruct_links_a_pre_existing_message_instead_of_duplicating(db_session):
    """Simulates a prior reconstruction attempt that created the message but
    crashed before linking `conversation_message_id` back — a later
    reconstruction attempt must find and link that same row, never insert a
    second one."""
    account = await _make_account(db_session)
    conversation = await _make_conversation(db_session, account)
    outbound_send = await _make_sent_outbound_send(db_session, conversation)
    pre_existing = await ConversationMessageRepository(db_session).create_if_not_duplicate(
        conversation_id=conversation.id,
        direction=MessageDirection.OUTBOUND,
        wa_message_id=outbound_send.wa_message_id,
        message_type="text",
        text_body=outbound_send.text_body,
        payload={"pre_existing": True},
        occurred_at=datetime.now(timezone.utc),
        status=MessageStatus.SENT,
        sent_at=datetime.now(timezone.utc),
    )
    service = _make_service(db_session)

    message = await service.reconstruct_outbound_message(outbound_send.id)

    assert message.id == pre_existing.id  # the EXISTING row, not a new one
    assert await _count_messages_with_wamid(db_session, outbound_send.wa_message_id) == 1
    relinked = await WhatsAppOutboundSendRepository(db_session).get_by_id(outbound_send.id)
    assert relinked.conversation_message_id == pre_existing.id


# --- Case 6: a status webhook arrived before reconstruction (H4) -----------


async def test_reconstruct_applies_a_status_that_arrived_before_it_existed(db_session):
    """H4 integration, reused (not reimplemented) — see
    `ConversationMessageRepository.create_if_not_duplicate`'s own
    reconciliation hook, which `reconstruct_outbound_message` inherits for
    free by routing through that same method."""
    account = await _make_account(db_session)
    conversation = await _make_conversation(db_session, account)
    outbound_send = await _make_sent_outbound_send(db_session, conversation)

    # The status webhook arrives (and is parked by H4) BEFORE any
    # ConversationMessage exists for this wamid.
    await ConversationMessageRepository(db_session).apply_status_update(
        wa_message_id=outbound_send.wa_message_id,
        status=MessageStatus.DELIVERED,
        status_timestamp=datetime.now(timezone.utc),
    )

    service = _make_service(db_session)
    message = await service.reconstruct_outbound_message(outbound_send.id)

    assert message.status == MessageStatus.DELIVERED  # reconciled automatically, not just SENT
    assert message.delivered_at is not None
    assert await _count_messages_with_wamid(db_session, outbound_send.wa_message_id) == 1


# --- Realtime integration ----------------------------------------------------


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(isolated_redis_url())
    await client.client.flushdb()
    yield client
    await client.close()


async def _subscribe(redis_client: RedisClient, user_id: uuid.UUID):
    pubsub = redis_client.client.pubsub()
    await pubsub.subscribe(user_channel(user_id))
    await pubsub.get_message(timeout=2.0)
    return pubsub


async def test_reconstruct_publishes_message_created_once(db_session, redis_client):
    account = await _make_account(db_session)
    conversation = await _make_conversation(db_session, account)
    outbound_send = await _make_sent_outbound_send(db_session, conversation)
    pubsub = await _subscribe(redis_client, account.user_id)
    service = _make_service(db_session, redis_client=redis_client)

    await service.reconstruct_outbound_message(outbound_send.id)

    event = await pubsub.get_message(ignore_subscribe_messages=True, timeout=3.0)
    assert event is not None
    payload = json.loads(event["data"])
    assert payload["event"] == "message.created"
    assert payload["data"]["wa_message_id"] == outbound_send.wa_message_id
    assert payload["data"]["direction"] == "OUTBOUND"

    # A second, idempotent reconstruction must NOT publish a duplicate event.
    await service.reconstruct_outbound_message(outbound_send.id)
    no_second_event = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
    assert no_second_event is None
    await pubsub.aclose()


# --- No Meta call, ever ------------------------------------------------------


async def test_reconstruction_never_touches_meta(db_session):
    """`_make_service` above never passes `whatsapp_client` — this test
    names that requirement explicitly rather than relying on it being
    implicit. If `reconstruct_outbound_message` ever called
    `self._whatsapp.send_text_message(...)`, this would raise
    `AttributeError` on `None`, not silently succeed."""
    account = await _make_account(db_session)
    conversation = await _make_conversation(db_session, account)
    outbound_send = await _make_sent_outbound_send(db_session, conversation)
    service = _make_service(db_session)
    assert service._whatsapp is None  # by construction

    message = await service.reconstruct_outbound_message(outbound_send.id)

    assert message is not None  # succeeded WITHOUT a whatsapp_client at all


# --- Case 7: reconstruction DB failure --------------------------------------


async def test_reconstruction_failure_leaves_the_sent_row_durable_and_discoverable(db_session, monkeypatch):
    """A DB failure during reconstruction must never touch the already-
    durable `SENT`/`wa_message_id` state, never resend via Meta (nothing
    here even has a Meta client to call), and must leave the row exactly as
    `list_sent_pending_reconstruction` would still find it."""
    account = await _make_account(db_session)
    conversation = await _make_conversation(db_session, account)
    outbound_send = await _make_sent_outbound_send(db_session, conversation)
    service = _make_service(db_session)

    async def _boom(self, **kwargs):
        raise RuntimeError("simulated DB failure during reconstruction")

    monkeypatch.setattr(ConversationMessageRepository, "create_if_not_duplicate", _boom)

    with pytest.raises(RuntimeError):
        await service.reconstruct_outbound_message(outbound_send.id)

    # The outbound send's own durable state must be completely untouched.
    reread = await WhatsAppOutboundSendRepository(db_session).get_by_id(outbound_send.id)
    assert reread.status == OutboundSendStatus.SENT
    assert reread.wa_message_id == outbound_send.wa_message_id
    assert reread.conversation_message_id is None  # never partially linked

    # Still discoverable by the exact query the worker's crash-recovery
    # sweep uses.
    pending = await WhatsAppOutboundSendRepository(db_session).list_sent_pending_reconstruction(limit=10)
    assert outbound_send.id in {row.id for row in pending}


# --- Case 4: two concurrent reconstruction attempts (real PostgreSQL) ------


@pytest_asyncio.fixture(autouse=True)
async def _dispose_engine_after_each_test():
    """Only the concurrency test below opens real, separately-committed
    sessions via `database.session_scope()` — same cross-event-loop
    reasoning as every other real-session test file in this service."""
    yield
    await database.dispose()


async def _seed_committed() -> tuple[uuid.UUID, uuid.UUID]:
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
            user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name=None
        )
        send = await WhatsAppOutboundSendRepository(session).create(
            conversation_id=conversation.id, user_id=account.user_id, idempotency_key=str(uuid.uuid4()),
            text_body="hello",
        )
        claimed = await WhatsAppOutboundSendRepository(session).claim(send.id)
        sent = await WhatsAppOutboundSendRepository(session).mark_sent(
            claimed.id, wa_message_id=f"wamid.{uuid.uuid4().hex[:12]}"
        )
        return sent.id, account.user_id


async def _reconstruct_committed(outbound_send_id: uuid.UUID):
    async with database.session_scope() as session:
        service = ConversationService(
            session=session,
            accounts_repo=WhatsAppAccountRepository(session),
            conversations_repo=ConversationRepository(session),
            messages_repo=ConversationMessageRepository(session),
            outbound_sends_repo=WhatsAppOutboundSendRepository(session),
        )
        return await service.reconstruct_outbound_message(outbound_send_id)


async def test_two_concurrent_reconstruction_attempts_yield_exactly_one_message():
    outbound_send_id, _ = await _seed_committed()
    barrier = asyncio.Barrier(2)

    async def contender():
        await barrier.wait()
        return await _reconstruct_committed(outbound_send_id)

    results = await asyncio.gather(contender(), contender(), return_exceptions=True)

    for result in results:
        assert not isinstance(result, Exception), f"reconstruction must never raise, got {result!r}"
    message_ids = {r.id for r in results}
    assert len(message_ids) == 1  # both calls converge on the SAME message

    async with database.session_scope() as session:
        outbound_send = await WhatsAppOutboundSendRepository(session).get_by_id(outbound_send_id)
        count = await session.scalar(
            select(func.count()).select_from(ConversationMessage).where(
                ConversationMessage.wa_message_id == outbound_send.wa_message_id
            )
        )
    assert count == 1
    assert outbound_send.conversation_message_id in message_ids
