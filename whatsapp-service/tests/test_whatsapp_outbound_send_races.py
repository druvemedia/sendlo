"""H3-2 concurrency and transaction-boundary tests for
`WhatsAppOutboundSendRepository`, run against REAL, separately-committed
sessions/connections (via the shared `database` engine) — mirrors
gmb-service's `test_gmb_post_schedule_races.py` exactly: every contender
runs in its own session, so the outcome is decided by Postgres row locking
and the atomic `UPDATE ... WHERE status = ...` statements themselves, never
by mocks or single-threaded sequencing.

`tests/conftest.py`'s rollback-per-test `db_session` fixture cannot be used
here: its outer transaction is never actually committed, so a second,
genuinely independent session could never observe anything done through it
— which is exactly why the plain repository tests
(`test_whatsapp_outbound_send_repository.py`) and these race/rollback tests
live in separate files.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from app.db.session import database
from app.models.enums import OutboundSendStatus, SendFailureCategory
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.repositories.whatsapp_outbound_send_repository import WhatsAppOutboundSendRepository

pytestmark = pytest.mark.asyncio

ROUNDS = 8


@pytest_asyncio.fixture(autouse=True)
async def _dispose_engine_after_each_test():
    """pytest-asyncio gives each test function its own event loop, but
    `database` is one module-level engine/connection pool shared across all
    of them — a connection checked out on one test's loop breaks if reused
    on the next test's loop. Same "dispose after a loop-bound use" fix
    `test_conversations_api.py`/`test_outbox_worker.py`/gmb-service's own
    `test_gmb_post_schedule_races.py` already document for the identical
    reason; needed here specifically because (unlike the rollback-based
    `db_session` fixture) every test in this file opens real, separately-
    committed connections via `database.session_scope()`/`session_factory`.
    """
    yield
    await database.dispose()


async def _seed_conversation() -> tuple[uuid.UUID, uuid.UUID]:
    """Returns (user_id, conversation_id) for a real, committed account +
    conversation — fresh UUIDs per call, same "no explicit cleanup, rely on
    uniqueness" convention already used by this service's own
    `test_conversations_api.py`."""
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


async def _create_send(user_id: uuid.UUID, conversation_id: uuid.UUID) -> uuid.UUID:
    async with database.session_scope() as session:
        send = await WhatsAppOutboundSendRepository(session).create(
            conversation_id=conversation_id,
            user_id=user_id,
            idempotency_key=str(uuid.uuid4()),
            text_body="hello",
        )
        return send.id


async def _claim_committed(send_id: uuid.UUID):
    """A claim attempt in its own committed session — what a real worker
    process would do."""
    async with database.session_scope() as session:
        return await WhatsAppOutboundSendRepository(session).claim(send_id)


async def _fail_committed(send_id: uuid.UUID, *, category: SendFailureCategory, next_retry_at):
    """H3-6-B — claims then fails a row in its own committed session, so a
    subsequent requeue-race test starts from a genuinely durable `FAILED`
    row, not one still sitting in an uncommitted transaction."""
    async with database.session_scope() as session:
        repo = WhatsAppOutboundSendRepository(session)
        claimed = await repo.claim(send_id)
        return await repo.mark_failed(
            claimed.id, category=category, error="simulated failure", next_retry_at=next_retry_at
        )


async def _requeue_committed(send_id: uuid.UUID, *, max_attempts: int = 3):
    """A requeue attempt in its own committed session — what a real
    worker's retry sweep (`app/workers/whatsapp_outbound_worker.py`) does."""
    async with database.session_scope() as session:
        return await WhatsAppOutboundSendRepository(session).requeue_failed(send_id, max_attempts=max_attempts)


async def _backdate_claimed_at_committed(send_id: uuid.UUID, claimed_at: datetime) -> None:
    """H3-6-C — test-only precondition setup, committed in its own session:
    directly overrides `claimed_at` (bypassing `claim()`'s own `func.now()`)
    so a staleness race test doesn't need to sleep in real time."""
    async with database.session_scope() as session:
        send = await WhatsAppOutboundSendRepository(session).get_by_id(send_id)
        send.claimed_at = claimed_at


async def _recover_committed(send_id: uuid.UUID, *, stale_before: datetime):
    """A stale-recovery attempt in its own committed session — what a real
    worker's stale-recovery sweep (`app/workers/whatsapp_outbound_worker.py`)
    does."""
    async with database.session_scope() as session:
        return await WhatsAppOutboundSendRepository(session).recover_stale_sending(
            send_id, stale_before=stale_before
        )


async def _get(send_id: uuid.UUID):
    async with database.session_scope() as session:
        return await WhatsAppOutboundSendRepository(session).get_by_id(send_id)


async def _both(a, b):
    """Start two coroutine factories at the same instant — same helper
    shape as gmb-service's `test_gmb_post_schedule_races.py::_both`."""
    barrier = asyncio.Barrier(2)

    async def run(fn):
        await barrier.wait()
        return await fn()

    return await asyncio.gather(run(a), run(b))


# --- Test A: two concurrent claims on the SAME row -------------------------


async def test_two_concurrent_claims_on_the_same_row_exactly_one_wins():
    for _ in range(ROUNDS):
        user_id, conversation_id = await _seed_conversation()
        send_id = await _create_send(user_id, conversation_id)

        a, b = await _both(lambda: _claim_committed(send_id), lambda: _claim_committed(send_id))

        assert [a is not None, b is not None].count(True) == 1
        row = await _get(send_id)
        assert row.status == OutboundSendStatus.SENDING
        assert row.attempt_count == 1
        winner = a or b
        assert winner.id == send_id


async def test_many_concurrent_claims_on_the_same_row_still_exactly_one_wins():
    user_id, conversation_id = await _seed_conversation()
    send_id = await _create_send(user_id, conversation_id)
    barrier = asyncio.Barrier(6)

    async def run():
        await barrier.wait()
        return await _claim_committed(send_id)

    results = await asyncio.gather(*(run() for _ in range(6)))

    assert sum(r is not None for r in results) == 1
    row = await _get(send_id)
    assert row.attempt_count == 1  # not 6 — only the winner's claim incremented it


# --- Test B: two DIFFERENT QUEUED rows claimed independently ---------------


async def test_two_different_queued_rows_are_claimed_independently():
    user_id, conversation_id = await _seed_conversation()
    send_id_1 = await _create_send(user_id, conversation_id)
    send_id_2 = await _create_send(user_id, conversation_id)

    a, b = await _both(lambda: _claim_committed(send_id_1), lambda: _claim_committed(send_id_2))

    assert a is not None and a.id == send_id_1
    assert b is not None and b.id == send_id_2
    row_1 = await _get(send_id_1)
    row_2 = await _get(send_id_2)
    assert row_1.status == OutboundSendStatus.SENDING
    assert row_2.status == OutboundSendStatus.SENDING


# --- Test C (H3-6-B): two concurrent retry-requeue attempts on the SAME row


async def test_two_concurrent_requeue_attempts_on_the_same_failed_row_exactly_one_wins():
    for _ in range(ROUNDS):
        user_id, conversation_id = await _seed_conversation()
        send_id = await _create_send(user_id, conversation_id)
        past = datetime.now(timezone.utc) - timedelta(seconds=1)
        await _fail_committed(send_id, category=SendFailureCategory.NOT_SENT, next_retry_at=past)

        a, b = await _both(lambda: _requeue_committed(send_id), lambda: _requeue_committed(send_id))

        assert [a is not None, b is not None].count(True) == 1
        row = await _get(send_id)
        assert row.status == OutboundSendStatus.QUEUED
        assert row.attempt_count == 1  # requeue itself never increments it — only claim() does
        assert row.next_retry_at is None
        winner = a or b
        assert winner.id == send_id


# --- Test D (H3-6-C): two concurrent stale-recovery attempts on the SAME row


async def test_two_concurrent_stale_recoveries_on_the_same_row_exactly_one_wins():
    for _ in range(ROUNDS):
        user_id, conversation_id = await _seed_conversation()
        send_id = await _create_send(user_id, conversation_id)
        await _claim_committed(send_id)
        stale_before = datetime.now(timezone.utc) - timedelta(seconds=900)
        await _backdate_claimed_at_committed(send_id, stale_before - timedelta(seconds=1))

        a, b = await _both(
            lambda: _recover_committed(send_id, stale_before=stale_before),
            lambda: _recover_committed(send_id, stale_before=stale_before),
        )

        assert [a is not None, b is not None].count(True) == 1
        row = await _get(send_id)
        assert row.status == OutboundSendStatus.UNKNOWN
        assert row.attempt_count == 1  # recovery itself never touches it
        winner = a or b
        assert winner.id == send_id


# --- Transaction-boundary / crash-simulation tests (task §11) --------------


async def test_a_rolled_back_claim_leaves_the_row_queued_for_a_fresh_session():
    """Simulates a worker crashing after `claim()`'s flush but before its
    own transaction ever commits — the row must NOT be left SENDING for
    anyone else to observe."""
    user_id, conversation_id = await _seed_conversation()
    send_id = await _create_send(user_id, conversation_id)

    async with database.session_factory() as session:
        claimed = await WhatsAppOutboundSendRepository(session).claim(send_id)
        assert claimed is not None  # the claim itself succeeded, in-transaction
        await session.rollback()  # ...but the transaction is never committed

    row = await _get(send_id)  # a genuinely separate session/connection
    assert row.status == OutboundSendStatus.QUEUED
    assert row.attempt_count == 0
    assert row.claimed_at is None


async def test_a_rolled_back_mark_sent_does_not_persist_the_wa_message_id():
    """Simulates a crash between `mark_sent`'s flush and its transaction's
    commit — the wamid checkpoint must not partially persist."""
    user_id, conversation_id = await _seed_conversation()
    send_id = await _create_send(user_id, conversation_id)
    await _claim_committed(send_id)  # real, committed SENDING state
    wamid = f"wamid.{uuid.uuid4().hex[:12]}"

    async with database.session_factory() as session:
        result = await WhatsAppOutboundSendRepository(session).mark_sent(send_id, wa_message_id=wamid)
        assert result is not None
        assert result.wa_message_id == wamid
        await session.rollback()

    row = await _get(send_id)
    assert row.status == OutboundSendStatus.SENDING  # unchanged — still claimed, not SENT
    assert row.wa_message_id is None  # the wamid never actually persisted


async def test_a_rolled_back_mark_unknown_does_not_change_the_persisted_state():
    user_id, conversation_id = await _seed_conversation()
    send_id = await _create_send(user_id, conversation_id)
    await _claim_committed(send_id)

    async with database.session_factory() as session:
        result = await WhatsAppOutboundSendRepository(session).mark_unknown(send_id, reason="ReadTimeout")
        assert result is not None
        await session.rollback()

    row = await _get(send_id)
    assert row.status == OutboundSendStatus.SENDING
    assert row.last_error is None


async def test_a_rolled_back_mark_failed_does_not_persist_the_category_or_retry_time():
    user_id, conversation_id = await _seed_conversation()
    send_id = await _create_send(user_id, conversation_id)
    await _claim_committed(send_id)

    async with database.session_factory() as session:
        result = await WhatsAppOutboundSendRepository(session).mark_failed(
            send_id, category=SendFailureCategory.NOT_SENT, error="connect timeout"
        )
        assert result is not None
        await session.rollback()

    row = await _get(send_id)
    assert row.status == OutboundSendStatus.SENDING
    assert row.last_error is None
    assert row.next_retry_at is None
