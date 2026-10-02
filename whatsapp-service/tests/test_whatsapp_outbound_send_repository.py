"""Repository tests for `WhatsAppOutboundSendRepository` (H3-2), run against
the real (migrated) `whatsapp` schema via the standard rollback-per-test
`db_session` fixture (same posture as every other repository test file in
this service). Genuine cross-connection concurrency tests (the atomic
`claim()` race, and crash/rollback simulations that need a truly separate
session to observe) live in `test_whatsapp_outbound_send_races.py` instead,
since this fixture's own outer transaction is never actually committed and
so can't be observed from a second connection.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.exc import IntegrityError

from app.models.conversation import Conversation
from app.models.enums import OutboundSendStatus, SendFailureCategory
from app.models.whatsapp_outbound_send import WhatsAppOutboundSend
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.repositories.whatsapp_outbound_send_repository import (
    STALE_SENDING_RECOVERY_REASON,
    WhatsAppOutboundSendRepository,
    classify_unknown_reason,
    is_retryable_category,
    parse_failure_category,
)

pytestmark = pytest.mark.asyncio


async def _make_conversation(db_session, *, user_id: uuid.UUID | None = None) -> Conversation:
    account = await WhatsAppAccountRepository(db_session).upsert_by_phone_number_id(
        user_id=user_id or uuid.uuid4(),
        waba_id=f"waba-{uuid.uuid4().hex[:8]}",
        phone_number_id=f"phone-{uuid.uuid4().hex[:8]}",
        access_token="fake-token",
        display_phone_number=None,
        verified_name=None,
    )
    return await ConversationRepository(db_session).get_or_create(
        user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15559998888", contact_name=None
    )


async def _create(repo, conversation, **overrides) -> WhatsAppOutboundSend:
    defaults = dict(
        conversation_id=conversation.id,
        user_id=conversation.user_id,
        idempotency_key=str(uuid.uuid4()),
        text_body="hello",
    )
    defaults.update(overrides)
    return await repo.create(**defaults)


# --- create / lookup --------------------------------------------------------


async def test_create_persists_a_new_queued_row_with_defaults(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)

    send = await _create(repo, conversation)

    assert send.id is not None
    assert send.status == OutboundSendStatus.QUEUED
    assert send.attempt_count == 0
    assert send.wa_message_id is None


async def test_get_by_idempotency_key_returns_none_when_no_existing_request(db_session):
    repo = WhatsAppOutboundSendRepository(db_session)
    result = await repo.get_by_idempotency_key(user_id=uuid.uuid4(), idempotency_key="never-created")
    assert result is None


async def test_get_by_idempotency_key_retrieves_an_existing_request(db_session):
    """Test G (task spec)."""
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    key = str(uuid.uuid4())
    created = await _create(repo, conversation, idempotency_key=key)

    found = await repo.get_by_idempotency_key(user_id=conversation.user_id, idempotency_key=key)

    assert found is not None
    assert found.id == created.id


async def test_different_users_may_use_the_same_idempotency_key(db_session):
    """Test H (task spec)."""
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    key = str(uuid.uuid4())
    other_user_id = uuid.uuid4()

    await _create(repo, conversation, idempotency_key=key, user_id=conversation.user_id)
    second = await _create(repo, conversation, idempotency_key=key, user_id=other_user_id)  # must not raise

    assert (await repo.get_by_idempotency_key(user_id=conversation.user_id, idempotency_key=key)).id != second.id
    assert (await repo.get_by_idempotency_key(user_id=other_user_id, idempotency_key=key)).id == second.id


async def test_duplicate_user_idempotency_key_raises_integrity_error(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    key = str(uuid.uuid4())
    await _create(repo, conversation, idempotency_key=key)

    with pytest.raises(IntegrityError):
        await _create(repo, conversation, idempotency_key=key)


async def test_create_with_nonexistent_conversation_id_raises_integrity_error(db_session):
    """Failure/constraint test (task §11): a DB constraint failure (here,
    the conversation_id FK) must propagate, not be swallowed."""
    repo = WhatsAppOutboundSendRepository(db_session)
    with pytest.raises(IntegrityError):
        await repo.create(
            conversation_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            idempotency_key=str(uuid.uuid4()),
            text_body="hello",
        )


# --- claim -------------------------------------------------------------


async def test_claim_transitions_queued_to_sending_and_increments_attempt_count(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)

    claimed = await repo.claim(send.id)

    assert claimed is not None
    assert claimed.status == OutboundSendStatus.SENDING
    assert claimed.attempt_count == 1
    assert claimed.claimed_at is not None


@pytest.mark.parametrize(
    "terminal_status_setup",
    ["sent", "failed", "unknown", "still_queued_but_claimed_by_someone_else"],
)
async def test_claim_a_non_queued_row_returns_none(db_session, terminal_status_setup):
    """Sequential proof that an invalid claim target is rejected (Tests C,
    D, E of the task spec) — the genuinely concurrent version of "two
    workers race a QUEUED row" (Test A) lives in
    `test_whatsapp_outbound_send_races.py`, since that needs two real,
    separately-committed sessions to be meaningful."""
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)

    if terminal_status_setup == "sent":
        claimed = await repo.claim(send.id)
        await repo.mark_sent(claimed.id, wa_message_id=f"wamid.{uuid.uuid4().hex[:12]}")
    elif terminal_status_setup == "failed":
        claimed = await repo.claim(send.id)
        await repo.mark_failed(claimed.id, category=SendFailureCategory.NOT_SENT, error="connect timeout")
    elif terminal_status_setup == "unknown":
        claimed = await repo.claim(send.id)
        await repo.mark_unknown(claimed.id, reason="ReadTimeout")
    elif terminal_status_setup == "still_queued_but_claimed_by_someone_else":
        await repo.claim(send.id)  # now SENDING — a second claim attempt must fail

    second_attempt = await repo.claim(send.id)

    assert second_attempt is None


async def test_claim_a_nonexistent_row_returns_none(db_session):
    repo = WhatsAppOutboundSendRepository(db_session)
    assert await repo.claim(uuid.uuid4()) is None


# --- mark_sent -----------------------------------------------------------


async def test_mark_sent_transitions_sending_to_sent_and_checkpoints_wa_message_id(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    claimed = await repo.claim(send.id)
    wamid = f"wamid.{uuid.uuid4().hex[:12]}"

    result = await repo.mark_sent(claimed.id, wa_message_id=wamid)

    assert result is not None
    assert result.status == OutboundSendStatus.SENT
    assert result.wa_message_id == wamid


async def test_mark_sent_on_a_queued_row_returns_none(db_session):
    """QUEUED -> SENT directly (skipping SENDING) must be rejected —
    exactly the kind of arbitrary transition the design forbids."""
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)

    result = await repo.mark_sent(send.id, wa_message_id=f"wamid.{uuid.uuid4().hex[:12]}")

    assert result is None


async def test_mark_sent_twice_on_the_same_row_is_rejected_the_second_time(db_session):
    """SENT -> SENT (a duplicate call) must not silently succeed again —
    the row is already terminal."""
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    claimed = await repo.claim(send.id)
    await repo.mark_sent(claimed.id, wa_message_id=f"wamid.{uuid.uuid4().hex[:12]}")

    second_call = await repo.mark_sent(claimed.id, wa_message_id=f"wamid.{uuid.uuid4().hex[:12]}")

    assert second_call is None


async def test_mark_sent_on_a_failed_row_returns_none(db_session):
    """FAILED -> SENT must be rejected — one of the explicitly forbidden
    arbitrary transitions."""
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    claimed = await repo.claim(send.id)
    await repo.mark_failed(claimed.id, category=SendFailureCategory.NOT_SENT, error="connect timeout")

    result = await repo.mark_sent(claimed.id, wa_message_id=f"wamid.{uuid.uuid4().hex[:12]}")

    assert result is None


async def test_duplicate_wa_message_id_cannot_be_marked_sent(db_session):
    """Test F (task spec) — the partial unique index (H3-1) must reject two
    different outbound-send rows claiming the same wamid."""
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    wamid = f"wamid.{uuid.uuid4().hex[:12]}"

    first = await repo.claim((await _create(repo, conversation)).id)
    await repo.mark_sent(first.id, wa_message_id=wamid)

    second = await repo.claim((await _create(repo, conversation)).id)
    with pytest.raises(IntegrityError):
        await repo.mark_sent(second.id, wa_message_id=wamid)


# --- mark_failed -----------------------------------------------------------


async def test_mark_failed_records_category_and_message_in_last_error(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    claimed = await repo.claim(send.id)

    result = await repo.mark_failed(
        claimed.id, category=SendFailureCategory.CONFIRMED_REJECTED_TERMINAL, error="Invalid recipient"
    )

    assert result.status == OutboundSendStatus.FAILED
    assert parse_failure_category(result.last_error) == SendFailureCategory.CONFIRMED_REJECTED_TERMINAL
    assert "Invalid recipient" in result.last_error
    assert result.next_retry_at is None


async def test_mark_failed_accepts_next_retry_at_for_a_retryable_category(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    claimed = await repo.claim(send.id)
    retry_at = datetime.now(timezone.utc) + timedelta(seconds=60)

    result = await repo.mark_failed(
        claimed.id, category=SendFailureCategory.NOT_SENT, error="connect timeout", next_retry_at=retry_at
    )

    assert result.status == OutboundSendStatus.FAILED
    assert parse_failure_category(result.last_error) == SendFailureCategory.NOT_SENT
    assert is_retryable_category(parse_failure_category(result.last_error)) is True
    assert result.next_retry_at == retry_at
    # mark_failed never itself requeues — see repository module docstring.
    assert result.status != OutboundSendStatus.QUEUED


async def test_mark_failed_rejects_next_retry_at_for_a_terminal_category(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    claimed = await repo.claim(send.id)

    with pytest.raises(ValueError):
        await repo.mark_failed(
            claimed.id,
            category=SendFailureCategory.CONFIRMED_REJECTED_TERMINAL,
            error="Invalid recipient",
            next_retry_at=datetime.now(timezone.utc) + timedelta(seconds=60),
        )


async def test_mark_failed_on_a_queued_row_returns_none(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)

    result = await repo.mark_failed(send.id, category=SendFailureCategory.NOT_SENT, error="connect timeout")

    assert result is None


# --- mark_unknown ------------------------------------------------------


async def test_mark_unknown_transitions_sending_to_unknown(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    claimed = await repo.claim(send.id)

    result = await repo.mark_unknown(claimed.id, reason="ReadTimeout: no response before deadline")

    assert result.status == OutboundSendStatus.UNKNOWN
    assert result.last_error == "ReadTimeout: no response before deadline"
    # An UNKNOWN row's last_error is never category-prefixed — it has no
    # SendFailureCategory by definition (see module docstring).
    assert parse_failure_category(result.last_error) is None


async def test_mark_unknown_on_a_queued_row_returns_none(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)

    result = await repo.mark_unknown(send.id, reason="should not apply")

    assert result is None


async def test_mark_unknown_on_an_already_unknown_row_returns_none(db_session):
    """UNKNOWN is terminal — a second call must not succeed or overwrite
    the original reason."""
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    claimed = await repo.claim(send.id)
    await repo.mark_unknown(claimed.id, reason="first reason")

    second = await repo.mark_unknown(claimed.id, reason="second reason")

    assert second is None
    reread = await repo.get_by_id(claimed.id)
    assert reread.last_error == "first reason"


# --- list_retry_due / requeue_failed (H3-6-B) -----------------------------


async def _fail(
    repo: WhatsAppOutboundSendRepository,
    send: WhatsAppOutboundSend,
    *,
    category: SendFailureCategory,
    next_retry_at: datetime | None,
) -> WhatsAppOutboundSend:
    claimed = await repo.claim(send.id)
    return await repo.mark_failed(
        claimed.id, category=category, error="simulated failure", next_retry_at=next_retry_at
    )


async def _set_attempt_count(db_session, send: WhatsAppOutboundSend, attempt_count: int) -> None:
    """Test-only precondition setup — directly overrides `attempt_count`
    (bypassing the atomic `claim()` increment) so attempt-budget boundary
    tests don't need to drive N full claim/fail/requeue cycles just to
    reach a given count."""
    send.attempt_count = attempt_count
    await db_session.flush()


async def test_requeue_failed_transitions_not_sent_failure_to_queued(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    failed = await _fail(repo, send, category=SendFailureCategory.NOT_SENT, next_retry_at=past)

    result = await repo.requeue_failed(failed.id, max_attempts=3)

    assert result is not None
    assert result.status == OutboundSendStatus.QUEUED
    assert result.id == send.id
    assert result.idempotency_key == send.idempotency_key
    assert result.next_retry_at is None


async def test_requeue_failed_transitions_429_failure_to_queued(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    failed = await _fail(
        repo, send, category=SendFailureCategory.CONFIRMED_REJECTED_RETRYABLE, next_retry_at=past
    )

    result = await repo.requeue_failed(failed.id, max_attempts=3)

    assert result is not None
    assert result.status == OutboundSendStatus.QUEUED


async def test_requeue_failed_does_not_reset_attempt_count(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    failed = await _fail(repo, send, category=SendFailureCategory.NOT_SENT, next_retry_at=past)
    assert failed.attempt_count == 1

    result = await repo.requeue_failed(failed.id, max_attempts=3)

    assert result.attempt_count == 1  # requeue is not itself a new attempt — only claim() increments it


async def test_requeue_failed_with_future_next_retry_at_is_not_requeued(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    future = datetime.now(timezone.utc) + timedelta(seconds=3600)
    failed = await _fail(repo, send, category=SendFailureCategory.NOT_SENT, next_retry_at=future)

    result = await repo.requeue_failed(failed.id, max_attempts=3)

    assert result is None
    reread = await repo.get_by_id(failed.id)
    assert reread.status == OutboundSendStatus.FAILED


async def test_requeue_failed_with_next_retry_at_just_before_now_is_requeued(db_session):
    """`next_retry_at <= now` — a row due even a moment ago must be
    requeued. Uses a small negative offset rather than an exact
    `datetime.now()` equality to avoid flakiness from clock skew between
    the test process and the Postgres server (whose `now()` is the actual
    correctness authority here — see `requeue_failed`'s own docstring)."""
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    claimed = await repo.claim(send.id)
    failed = await repo.mark_failed(
        claimed.id,
        category=SendFailureCategory.NOT_SENT,
        error="due now",
        next_retry_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )

    result = await repo.requeue_failed(failed.id, max_attempts=3)

    assert result is not None
    assert result.status == OutboundSendStatus.QUEUED


async def test_requeue_failed_with_null_next_retry_at_is_not_requeued(db_session):
    """A FAILED row with `next_retry_at IS NULL` (recorded without a retry
    schedule) must never be requeued, regardless of its category."""
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    failed = await _fail(repo, send, category=SendFailureCategory.NOT_SENT, next_retry_at=None)

    result = await repo.requeue_failed(failed.id, max_attempts=3)

    assert result is None


async def test_requeue_failed_allowed_when_attempt_count_below_max(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    failed = await _fail(repo, send, category=SendFailureCategory.NOT_SENT, next_retry_at=past)
    await _set_attempt_count(db_session, failed, 2)

    result = await repo.requeue_failed(failed.id, max_attempts=3)

    assert result is not None
    assert result.status == OutboundSendStatus.QUEUED


async def test_requeue_failed_refused_when_attempt_count_at_max(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    failed = await _fail(repo, send, category=SendFailureCategory.NOT_SENT, next_retry_at=past)
    await _set_attempt_count(db_session, failed, 3)

    result = await repo.requeue_failed(failed.id, max_attempts=3)

    assert result is None
    reread = await repo.get_by_id(failed.id)
    assert reread.status == OutboundSendStatus.FAILED  # exhausted retryable failure stays FAILED, not requeued


async def test_requeue_failed_refuses_terminal_4xx_category(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    claimed = await repo.claim(send.id)
    failed = await repo.mark_failed(
        claimed.id, category=SendFailureCategory.CONFIRMED_REJECTED_TERMINAL, error="Invalid recipient"
    )

    result = await repo.requeue_failed(failed.id, max_attempts=3)

    assert result is None


async def test_requeue_failed_refuses_an_unknown_row(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    claimed = await repo.claim(send.id)
    unknown = await repo.mark_unknown(claimed.id, reason="ReadTimeout")

    result = await repo.requeue_failed(unknown.id, max_attempts=3)

    assert result is None


async def test_requeue_failed_refuses_a_sent_row(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    claimed = await repo.claim(send.id)
    sent = await repo.mark_sent(claimed.id, wa_message_id=f"wamid.{uuid.uuid4().hex[:12]}")

    result = await repo.requeue_failed(sent.id, max_attempts=3)

    assert result is None


async def test_requeue_failed_refuses_a_queued_row(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)

    result = await repo.requeue_failed(send.id, max_attempts=3)

    assert result is None


async def test_requeue_failed_refuses_a_sending_row(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    await repo.claim(send.id)  # now SENDING, never FAILED

    result = await repo.requeue_failed(send.id, max_attempts=3)

    assert result is None


async def test_list_retry_due_returns_due_retryable_failed_rows_only(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    future = datetime.now(timezone.utc) + timedelta(seconds=3600)

    due_not_sent = await _fail(
        repo, await _create(repo, conversation), category=SendFailureCategory.NOT_SENT, next_retry_at=past
    )
    due_429 = await _fail(
        repo,
        await _create(repo, conversation),
        category=SendFailureCategory.CONFIRMED_REJECTED_RETRYABLE,
        next_retry_at=past,
    )
    not_due_yet = await _fail(
        repo, await _create(repo, conversation), category=SendFailureCategory.NOT_SENT, next_retry_at=future
    )
    terminal = await _fail(
        repo,
        await _create(repo, conversation),
        category=SendFailureCategory.CONFIRMED_REJECTED_TERMINAL,
        next_retry_at=None,
    )
    still_queued = await _create(repo, conversation)

    results = {row.id for row in await repo.list_retry_due(max_attempts=3)}

    assert due_not_sent.id in results
    assert due_429.id in results
    assert not_due_yet.id not in results
    assert terminal.id not in results
    assert still_queued.id not in results


@pytest.mark.parametrize("scenario", ["wrong_id", "not_due", "exhausted", "not_failed"])
async def test_requeue_failed_refuses_a_confirmed_rejected_retryable_row_when_ineligible(db_session, scenario):
    """H3-6-B predicate-grouping regression: the retryable-category `OR`
    condition (`last_error starts with NOT_SENT OR ... CONFIRMED_REJECTED_RETRYABLE`)
    must be grouped with, never able to short-circuit past, the rest of the
    eligibility predicate. Proven here specifically for
    `CONFIRMED_REJECTED_RETRYABLE` (429) — the other retryable category,
    not just `NOT_SENT` (already covered by the tests above) — across every
    other independent way a row can be ineligible: wrong id (a real
    eligible 429 row exists, but isn't the one targeted), not yet due,
    attempt-exhausted, and not `FAILED` at all. If the `OR` were ever
    ungrouped (e.g. `... AND next_retry_at <= now() AND last_error LIKE
    'NOT_SENT%' OR last_error LIKE 'CONFIRMED_REJECTED_RETRYABLE%'`), this
    would incorrectly match a 429 row regardless of id/due-ness/attempt
    budget/status — every assertion below would then fail with `is not
    None` instead of `is None`.
    """
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    future = datetime.now(timezone.utc) + timedelta(seconds=3600)

    if scenario == "not_failed":
        target_id = send.id  # still QUEUED — never reaches FAILED at all
    else:
        next_retry_at = future if scenario == "not_due" else past
        failed = await _fail(
            repo, send, category=SendFailureCategory.CONFIRMED_REJECTED_RETRYABLE, next_retry_at=next_retry_at
        )
        if scenario == "exhausted":
            await _set_attempt_count(db_session, failed, 3)
        target_id = uuid.uuid4() if scenario == "wrong_id" else failed.id

    result = await repo.requeue_failed(target_id, max_attempts=3)

    assert result is None


async def test_list_retry_due_excludes_attempt_exhausted_rows(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    failed = await _fail(
        repo, await _create(repo, conversation), category=SendFailureCategory.NOT_SENT, next_retry_at=past
    )
    await _set_attempt_count(db_session, failed, 3)

    results = {row.id for row in await repo.list_retry_due(max_attempts=3)}

    assert failed.id not in results


# --- taxonomy helpers ----------------------------------------------------


async def test_parse_failure_category_returns_none_for_empty_last_error():
    assert parse_failure_category(None) is None
    assert parse_failure_category("") is None


async def test_parse_failure_category_returns_none_for_an_unrecognized_prefix():
    assert parse_failure_category("some unrelated free-text message") is None


async def test_is_retryable_category_matches_the_approved_taxonomy():
    assert is_retryable_category(SendFailureCategory.NOT_SENT) is True
    assert is_retryable_category(SendFailureCategory.CONFIRMED_REJECTED_RETRYABLE) is True
    assert is_retryable_category(SendFailureCategory.CONFIRMED_REJECTED_TERMINAL) is False
    assert is_retryable_category(None) is False


# --- list_stale_sending / recover_stale_sending (H3-6-C) --------------------


async def _backdate_claimed_at(db_session, send: WhatsAppOutboundSend, claimed_at: datetime) -> None:
    """Test-only precondition setup — directly overrides `claimed_at`
    (bypassing `claim()`'s own `func.now()`) so staleness boundary tests
    don't need to sleep in real time. Same convention as
    `_set_attempt_count` above."""
    send.claimed_at = claimed_at
    await db_session.flush()


async def test_recover_stale_sending_transitions_an_abandoned_claim_to_unknown(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    claimed = await repo.claim(send.id)
    await _backdate_claimed_at(db_session, claimed, datetime.now(timezone.utc) - timedelta(seconds=1000))
    stale_before = datetime.now(timezone.utc) - timedelta(seconds=900)

    result = await repo.recover_stale_sending(claimed.id, stale_before=stale_before)

    assert result is not None
    assert result.status == OutboundSendStatus.UNKNOWN
    assert result.id == send.id
    assert result.idempotency_key == send.idempotency_key
    assert result.last_error == STALE_SENDING_RECOVERY_REASON
    assert result.next_retry_at is None
    assert result.attempt_count == 1  # unchanged by recovery
    assert parse_failure_category(result.last_error) is None  # never category-prefixed


async def test_recover_stale_sending_leaves_a_fresh_sending_row_untouched(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    claimed = await repo.claim(send.id)  # claimed_at = now(), fresh
    stale_before = datetime.now(timezone.utc) - timedelta(seconds=900)

    result = await repo.recover_stale_sending(claimed.id, stale_before=stale_before)

    assert result is None
    reread = await repo.get_by_id(claimed.id)
    assert reread.status == OutboundSendStatus.SENDING


async def test_recover_stale_sending_never_touches_a_row_with_null_claimed_at(db_session):
    """Defensive: a `SENDING` row should never have a NULL `claimed_at` in
    practice (`claim()` always sets it), but the eligibility predicate
    explicitly guards against it anyway rather than relying on that
    invariant holding forever."""
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    claimed = await repo.claim(send.id)
    claimed.claimed_at = None
    await db_session.flush()
    stale_before = datetime.now(timezone.utc) + timedelta(seconds=3600)  # everything would be "stale" by this bound

    result = await repo.recover_stale_sending(claimed.id, stale_before=stale_before)

    assert result is None


@pytest.mark.parametrize(
    "target_status",
    [OutboundSendStatus.QUEUED, OutboundSendStatus.SENT, OutboundSendStatus.FAILED, OutboundSendStatus.UNKNOWN],
)
async def test_recover_stale_sending_refuses_a_non_sending_row(db_session, target_status):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)

    if target_status == OutboundSendStatus.QUEUED:
        target_id = send.id
    else:
        claimed = await repo.claim(send.id)
        if target_status == OutboundSendStatus.SENT:
            row = await repo.mark_sent(claimed.id, wa_message_id=f"wamid.{uuid.uuid4().hex[:12]}")
        elif target_status == OutboundSendStatus.FAILED:
            row = await repo.mark_failed(claimed.id, category=SendFailureCategory.NOT_SENT, error="x")
        else:
            row = await repo.mark_unknown(claimed.id, reason="x")
        target_id = row.id
        # Old enough that only `status` disqualifies it, not `claimed_at`.
        await _backdate_claimed_at(db_session, row, datetime.now(timezone.utc) - timedelta(seconds=1000))

    stale_before = datetime.now(timezone.utc) - timedelta(seconds=1)

    result = await repo.recover_stale_sending(target_id, stale_before=stale_before)

    assert result is None


async def test_recover_stale_sending_at_exact_threshold_boundary_is_recoverable(db_session):
    """`claimed_at <= stale_before` — a claim exactly AT the threshold must
    be recoverable, not excluded by an off-by-one comparison. Both
    timestamps are literal Python-computed values (never `func.now()`
    here), so this is a pure equality comparison with no server/client
    clock-skew risk."""
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    claimed = await repo.claim(send.id)
    exact_boundary = datetime.now(timezone.utc) - timedelta(seconds=900)
    await _backdate_claimed_at(db_session, claimed, exact_boundary)

    result = await repo.recover_stale_sending(claimed.id, stale_before=exact_boundary)

    assert result is not None
    assert result.status == OutboundSendStatus.UNKNOWN


async def test_recover_stale_sending_just_newer_than_threshold_is_not_recoverable(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    claimed = await repo.claim(send.id)
    stale_before = datetime.now(timezone.utc) - timedelta(seconds=900)
    just_newer = stale_before + timedelta(seconds=1)  # claimed 1s after the stale-before threshold
    await _backdate_claimed_at(db_session, claimed, just_newer)

    result = await repo.recover_stale_sending(claimed.id, stale_before=stale_before)

    assert result is None
    reread = await repo.get_by_id(claimed.id)
    assert reread.status == OutboundSendStatus.SENDING


async def test_list_stale_sending_returns_only_stale_sending_rows(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    stale_before = datetime.now(timezone.utc) - timedelta(seconds=900)

    stale_send = await _create(repo, conversation)
    stale_claimed = await repo.claim(stale_send.id)
    await _backdate_claimed_at(db_session, stale_claimed, stale_before - timedelta(seconds=1))

    fresh_send = await _create(repo, conversation)
    await repo.claim(fresh_send.id)  # claimed_at = now(), not stale

    still_queued = await _create(repo, conversation)

    results = {row.id for row in await repo.list_stale_sending(stale_before=stale_before)}

    assert stale_send.id in results
    assert fresh_send.id not in results
    assert still_queued.id not in results


# --- get_unknown_for_investigation / classify_unknown_reason (H3-6-D) -------


async def test_get_unknown_for_investigation_returns_an_unknown_row(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    claimed = await repo.claim(send.id)
    unknown = await repo.mark_unknown(claimed.id, reason="ReadTimeout")

    result = await repo.get_unknown_for_investigation(unknown.id)

    assert result is not None
    assert result.id == send.id
    assert result.status == OutboundSendStatus.UNKNOWN


@pytest.mark.parametrize(
    "target_status", [OutboundSendStatus.QUEUED, OutboundSendStatus.SENDING, OutboundSendStatus.SENT, OutboundSendStatus.FAILED]
)
async def test_get_unknown_for_investigation_refuses_a_non_unknown_row(db_session, target_status):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)

    if target_status == OutboundSendStatus.QUEUED:
        target_id = send.id
    else:
        claimed = await repo.claim(send.id)
        if target_status == OutboundSendStatus.SENDING:
            target_id = claimed.id
        elif target_status == OutboundSendStatus.SENT:
            target_id = (await repo.mark_sent(claimed.id, wa_message_id=f"wamid.{uuid.uuid4().hex[:12]}")).id
        else:
            target_id = (await repo.mark_failed(claimed.id, category=SendFailureCategory.NOT_SENT, error="x")).id

    result = await repo.get_unknown_for_investigation(target_id)

    assert result is None


async def test_get_unknown_for_investigation_returns_none_for_a_missing_id(db_session):
    repo = WhatsAppOutboundSendRepository(db_session)
    assert await repo.get_unknown_for_investigation(uuid.uuid4()) is None


async def test_get_unknown_for_investigation_never_mutates_the_row(db_session):
    conversation = await _make_conversation(db_session)
    repo = WhatsAppOutboundSendRepository(db_session)
    send = await _create(repo, conversation)
    claimed = await repo.claim(send.id)
    unknown = await repo.mark_unknown(claimed.id, reason="ReadTimeout")

    await repo.get_unknown_for_investigation(unknown.id)
    await repo.get_unknown_for_investigation(unknown.id)
    reread = await repo.get_by_id(unknown.id)

    assert reread.status == OutboundSendStatus.UNKNOWN
    assert reread.attempt_count == unknown.attempt_count
    assert reread.next_retry_at == unknown.next_retry_at
    assert reread.last_error == unknown.last_error
    assert reread.updated_at == unknown.updated_at


@pytest.mark.parametrize(
    "last_error,expected",
    [
        (None, None),
        ("", None),
        (STALE_SENDING_RECOVERY_REASON, "STALE_SENDING_RECOVERY"),
        ("2xx response without a valid wamid", "ACCEPTED_WITHOUT_WAMID"),
        ("WriteTimeout: x (ambiguous — see H3 design doc): boom", "WRITE_TIMEOUT"),
        ("ReadTimeout: x (ambiguous — see H3 design doc): boom", "READ_TIMEOUT"),
        ("HTTP 500 (ambiguous — see H3 design doc): boom", "HTTP_5XX"),
        ("HTTP 502 (ambiguous — see H3 design doc): boom", "HTTP_5XX"),
        ("RemoteProtocolError: x (ambiguous — see H3 design doc): boom", "TRANSPORT_AMBIGUOUS"),
        ("unclassified error (treated as ambiguous): boom", "TRANSPORT_AMBIGUOUS"),
        ("some completely unrelated free text", None),
    ],
)
async def test_classify_unknown_reason(last_error, expected):
    assert classify_unknown_reason(last_error) == expected
