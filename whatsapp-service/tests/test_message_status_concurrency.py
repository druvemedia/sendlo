"""Two status events for one message at the same time (WA-2, audit I-5/I-6),
on real, separately committed sessions — Postgres locks decide, not mocks."""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.db.session import database
from app.models.enums import MessageDirection, MessageStatus
from app.models.whatsapp_unmatched_status import WhatsAppUnmatchedStatus
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository

pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
ROUNDS = 8


@pytest_asyncio.fixture(autouse=True)
async def _dispose_engine():
    yield
    await database.dispose()


async def _conversation() -> uuid.UUID:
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
            user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15550001", contact_name=None
        )
        return conversation.id


async def _create(session, conversation_id: uuid.UUID, wamid: str):
    return await ConversationMessageRepository(session).create_if_not_duplicate(
        conversation_id=conversation_id,
        direction=MessageDirection.OUTBOUND,
        wa_message_id=wamid,
        message_type="text",
        text_body="hello",
        payload={},
        occurred_at=T0,
        status=MessageStatus.SENT,
        sent_at=T0,
    )


async def _sent_message() -> str:
    wamid = f"wamid.{uuid.uuid4().hex}"
    conversation_id = await _conversation()
    async with database.session_scope() as session:
        await _create(session, conversation_id, wamid)
    return wamid


async def _apply(session, wamid: str, status: MessageStatus, minutes: int = 1, reason: str | None = None):
    return await ConversationMessageRepository(session).apply_status_update(
        wa_message_id=wamid, status=status, status_timestamp=T0 + timedelta(minutes=minutes), failed_reason=reason
    )


async def _apply_committed(wamid: str, status: MessageStatus, minutes: int = 1):
    async with database.session_scope() as session:
        return await _apply(session, wamid, status, minutes)


async def _load(wamid: str):
    async with database.session_scope() as session:
        message = await ConversationMessageRepository(session).get_by_wa_message_id(wamid)
        parked = await session.scalar(
            select(func.count())
            .select_from(WhatsAppUnmatchedStatus)
            .where(WhatsAppUnmatchedStatus.wa_message_id == wamid)
        )
        return message, parked


async def _assert_waits(task: asyncio.Task) -> None:
    done, _ = await asyncio.wait({task}, timeout=0.4)
    assert not done, "the second transaction did not wait for the first"


async def test_older_status_waits_for_the_newer_one_and_then_loses():
    wamid = await _sent_message()
    async with database.session_scope() as first:
        await _apply(first, wamid, MessageStatus.READ, 2)
        second = asyncio.create_task(_apply_committed(wamid, MessageStatus.DELIVERED, 1))
        await _assert_waits(second)

    assert await second is None
    message, _ = await _load(wamid)
    assert message.status == MessageStatus.READ


async def test_a_row_already_loaded_in_the_session_is_read_again():
    wamid = await _sent_message()
    async with database.session_scope() as session:
        # The reference keeps the row in the session's cache as SENT.
        cached = await ConversationMessageRepository(session).get_by_wa_message_id(wamid)
        assert cached.status == MessageStatus.SENT
        await _apply_committed(wamid, MessageStatus.READ, 2)
        assert await _apply(session, wamid, MessageStatus.DELIVERED, 1) is None

    message, _ = await _load(wamid)
    assert message.status == MessageStatus.READ


async def test_concurrent_delivered_and_read_always_end_as_read():
    for _ in range(ROUNDS):
        wamid = await _sent_message()
        await asyncio.gather(
            *(_apply_committed(wamid, s, m) for s, m in [(MessageStatus.DELIVERED, 1), (MessageStatus.READ, 2)] * 3)
        )
        message, _ = await _load(wamid)
        assert message.status == MessageStatus.READ


async def test_one_event_delivered_many_times_at_once_is_applied_once():
    wamid = await _sent_message()
    results = await asyncio.gather(*(_apply_committed(wamid, MessageStatus.DELIVERED) for _ in range(5)))
    assert sum(result is not None for result in results) == 1


async def test_status_arriving_while_its_message_is_being_created_is_applied():
    wamid, conversation_id = f"wamid.{uuid.uuid4().hex}", await _conversation()
    async with database.session_scope() as creator:
        await _create(creator, conversation_id, wamid)
        status = asyncio.create_task(_apply_committed(wamid, MessageStatus.DELIVERED))
        await _assert_waits(status)

    assert await status is not None
    message, parked = await _load(wamid)
    assert (message.status, parked) == (MessageStatus.DELIVERED, 0)


async def test_message_created_while_its_status_is_being_parked_picks_it_up():
    wamid, conversation_id = f"wamid.{uuid.uuid4().hex}", await _conversation()

    async def create():
        async with database.session_scope() as session:
            await _create(session, conversation_id, wamid)

    async with database.session_scope() as parker:
        await _apply(parker, wamid, MessageStatus.DELIVERED)
        creator = asyncio.create_task(create())
        await _assert_waits(creator)
    await creator

    message, parked = await _load(wamid)
    assert (message.status, parked) == (MessageStatus.DELIVERED, 0)


async def test_failure_never_overwrites_proof_that_the_message_arrived():
    wamid = await _sent_message()
    await _apply_committed(wamid, MessageStatus.DELIVERED, 5)
    assert await _apply_committed(wamid, MessageStatus.FAILED, 1) is None  # older than the delivery
    await _apply_committed(wamid, MessageStatus.READ, 6)
    assert await _apply_committed(wamid, MessageStatus.FAILED, 9) is None  # already read

    message, _ = await _load(wamid)
    assert message.status == MessageStatus.READ
    assert message.failed_reason is None


async def test_failure_after_delivery_is_still_accepted():
    wamid = await _sent_message()
    await _apply_committed(wamid, MessageStatus.DELIVERED, 1)
    assert await _apply_committed(wamid, MessageStatus.FAILED, 2) is not None
