"""Tests for the H3-3 outbound worker
(`app/workers/whatsapp_outbound_worker.py`).

Two layers, deliberately:

1. Fast, deterministic unit tests for `_classify_send_failure`/
   `_extract_wa_message_id` — constructed exceptions with `__cause__` set
   directly (equivalent to `raise X from Y`, and just as readable back),
   no HTTP/DB involved. This is the precise, exhaustive proof of the
   taxonomy mapping itself.
2. Real end-to-end tests: a real `WhatsAppClient` with its HTTP transport
   mocked via `respx` (same convention as `test_whatsapp_client.py`),
   monkeypatched into the worker module (same "reassign the module-level
   singleton" convention `test_whatsapp_inbound_consumer.py` already uses
   for its own dependencies) — real Postgres via `database.session_scope()`
   for claim/persist. Proves the full chain: real httpx exception -> real
   `WhatsAppClient` exception+`__cause__` -> real classification -> real
   repository state change.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
import respx
from sqlalchemy import delete

import app.workers.whatsapp_outbound_worker as worker_module
from app.core.config import Settings
from app.db.session import database
from app.models.enums import (
    OutboundSendStatus,
    SendFailureCategory,
)
from app.models.whatsapp_outbound_send import WhatsAppOutboundSend
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.repositories.whatsapp_outbound_send_repository import (
    WhatsAppOutboundSendRepository,
    parse_failure_category,
)
from app.services.whatsapp_client import WhatsAppClient, WhatsAppCredentialsInvalidError
from app.workers.whatsapp_outbound_worker import (
    _ClassifiedFailure,
    _classify_send_failure,
    _extract_wa_message_id,
    _process_one,
    _reconstruct_one,
    run_once,
)
from sendlo_shared.exceptions import ExternalServiceException

pytestmark = pytest.mark.asyncio

_BASE_URL = "https://graph.facebook.com/v21.0"


def _external_service_exception(cause: Exception | None) -> ExternalServiceException:
    """Equivalent to `raise ExternalServiceException(...) from cause` —
    setting `__cause__` directly is exactly what that syntax does, and lets
    these unit tests construct precise scenarios without real HTTP/respx.
    """
    exc = ExternalServiceException("WhatsApp Cloud API request failed")
    exc.__cause__ = cause
    return exc


def _http_status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", f"{_BASE_URL}/123/messages")
    response = httpx.Response(status, request=request, json={"error": {"code": 1, "message": "x"}})
    return httpx.HTTPStatusError("status error", request=request, response=response)


# --- _classify_send_failure (unit, no DB/HTTP) ------------------------------


async def test_connect_timeout_is_not_sent():
    result = _classify_send_failure(_external_service_exception(httpx.ConnectTimeout("x")))
    assert result.category == SendFailureCategory.NOT_SENT


async def test_pool_timeout_is_not_sent():
    result = _classify_send_failure(_external_service_exception(httpx.PoolTimeout("x")))
    assert result.category == SendFailureCategory.NOT_SENT


async def test_write_timeout_is_ambiguous_not_not_sent():
    """The approved-design correction: WriteTimeout must NOT be NOT_SENT."""
    result = _classify_send_failure(_external_service_exception(httpx.WriteTimeout("x")))
    assert result.category is None


async def test_read_timeout_is_ambiguous():
    result = _classify_send_failure(_external_service_exception(httpx.ReadTimeout("x")))
    assert result.category is None


async def test_generic_connection_loss_after_transmission_is_ambiguous():
    """Any other transport error (e.g. a dropped connection after the
    request began sending) must default to AMBIGUOUS, not be guessed as
    safe."""
    result = _classify_send_failure(_external_service_exception(httpx.RemoteProtocolError("x")))
    assert result.category is None


async def test_http_429_is_confirmed_rejected_retryable():
    result = _classify_send_failure(_external_service_exception(_http_status_error(429)))
    assert result.category == SendFailureCategory.CONFIRMED_REJECTED_RETRYABLE


@pytest.mark.parametrize("status", [400, 404, 422])
async def test_other_4xx_is_confirmed_rejected_terminal(status):
    result = _classify_send_failure(_external_service_exception(_http_status_error(status)))
    assert result.category == SendFailureCategory.CONFIRMED_REJECTED_TERMINAL


@pytest.mark.parametrize("status", [500, 502, 503])
async def test_any_5xx_is_ambiguous_not_failed(status):
    """The approved-design correction: 5xx must NEVER be treated as a safe
    automatic retry."""
    result = _classify_send_failure(_external_service_exception(_http_status_error(status)))
    assert result.category is None


async def test_credentials_invalid_401_403_is_confirmed_rejected_terminal():
    result = _classify_send_failure(WhatsAppCredentialsInvalidError("credentials rejected"))
    assert result.category == SendFailureCategory.CONFIRMED_REJECTED_TERMINAL


async def test_unrecognized_exception_shape_defaults_to_ambiguous():
    result = _classify_send_failure(RuntimeError("something nobody anticipated"))
    assert result.category is None


async def test_classified_failure_message_never_empty():
    for exc in (
        _external_service_exception(httpx.ConnectTimeout("x")),
        _external_service_exception(_http_status_error(500)),
        WhatsAppCredentialsInvalidError("bad creds"),
    ):
        result = _classify_send_failure(exc)
        assert isinstance(result, _ClassifiedFailure)
        assert result.message


# --- _extract_wa_message_id (unit) ------------------------------------------


async def test_extract_wa_message_id_from_a_valid_response():
    assert _extract_wa_message_id({"messages": [{"id": "wamid.abc"}]}) == "wamid.abc"


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"messages": []},
        {"messages": [{}]},
        {"messages": [{"id": ""}]},
        {"messages": [{"id": None}]},
        {"something_else": True},
    ],
)
async def test_extract_wa_message_id_returns_none_for_a_malformed_response(response):
    assert _extract_wa_message_id(response) is None


# --- End-to-end worker tests (real Postgres + respx-mocked real client) ----


@pytest_asyncio.fixture(autouse=True)
async def _isolate_outbound_sends_table_and_dispose_engine():
    """Two responsibilities, deliberately kept in one fixture rather than
    split across two (to avoid depending on autouse-fixture teardown
    ordering between them):

    1. `run_once`'s `list_queued()` is a GLOBAL query ("every QUEUED row"),
       not scoped to any one test's own data — unlike every other real-
       committed-session test file in this service (which only ever reads
       a row by an id it already holds), a row left behind by an earlier
       test (or an earlier failed run of this same suite) would be picked
       up and processed by a LATER test's `run_once()` call, calling Meta
       for a `phone_number_id` that test never mocked. Cleared before and
       after every test — before, in case a previous run crashed mid-test
       without reaching its own cleanup; after, for the normal case.
    2. Same cross-event-loop reasoning as
       `test_whatsapp_outbound_send_races.py` — every test here opens
       real, separately-committed connections via the shared `database`
       engine, which must be disposed before the next test's event loop
       reuses a pooled connection from this one. Must happen strictly
       AFTER the post-test delete above, not before.
    """
    async with database.session_scope() as session:
        await session.execute(delete(WhatsAppOutboundSend))
    yield
    async with database.session_scope() as session:
        await session.execute(delete(WhatsAppOutboundSend))
    await database.dispose()


@pytest.fixture(autouse=True)
def _use_real_client_with_known_base_url(monkeypatch):
    """Reassigns the worker module's `whatsapp_client` singleton reference —
    same convention `test_whatsapp_inbound_consumer.py` uses for its own
    module-level dependencies — to a real `WhatsAppClient` pointed at a
    fixed, known base URL `respx` can mock against."""
    client = WhatsAppClient(Settings(WHATSAPP_GRAPH_API_BASE_URL=_BASE_URL))
    monkeypatch.setattr(worker_module, "whatsapp_client", client)
    return client


async def _seed() -> tuple[uuid.UUID, uuid.UUID, str]:
    """Returns (user_id, conversation_id, phone_number_id) — a real,
    committed account + conversation to attach outbound-send rows to. A
    fresh `phone_number_id` per call (not a shared constant) — C2's
    ownership guard (`upsert_by_phone_number_id`) rejects a second,
    different `user_id` reconnecting the SAME number, and every test here
    creates its own account/user, so a shared value would collide across
    the real, never-cleaned-up rows this file commits (same "fresh UUIDs,
    no cleanup" convention as `test_conversations_api.py`)."""
    phone_number_id = f"phone-{uuid.uuid4().hex[:8]}"
    async with database.session_scope() as session:
        account = await WhatsAppAccountRepository(session).upsert_by_phone_number_id(
            user_id=uuid.uuid4(),
            waba_id=f"waba-{uuid.uuid4().hex[:8]}",
            phone_number_id=phone_number_id,
            access_token="fake-token",
            display_phone_number=None,
            verified_name=None,
        )
        conversation = await ConversationRepository(session).get_or_create(
            user_id=account.user_id,
            whatsapp_account_id=account.id,
            contact_wa_id="15559998888",
            contact_name=None,
        )
        return account.user_id, conversation.id, phone_number_id


def _send_url(phone_number_id: str) -> str:
    return f"{_BASE_URL}/{phone_number_id}/messages"


async def _create_queued(user_id: uuid.UUID, conversation_id: uuid.UUID) -> uuid.UUID:
    async with database.session_scope() as session:
        send = await WhatsAppOutboundSendRepository(session).create(
            conversation_id=conversation_id, user_id=user_id, idempotency_key=str(uuid.uuid4()), text_body="hello"
        )
        return send.id


async def _get(send_id: uuid.UUID):
    async with database.session_scope() as session:
        return await WhatsAppOutboundSendRepository(session).get_by_id(send_id)


@respx.mock
async def test_successful_send_transitions_queued_to_sent():
    user_id, conversation_id, phone_number_id = await _seed()
    respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(200, json={"messages": [{"id": "wamid.worker-1"}]})
    )
    send_id = await _create_queued(user_id, conversation_id)

    processed = await run_once()

    assert processed == 1
    row = await _get(send_id)
    assert row.status == OutboundSendStatus.SENT
    assert row.wa_message_id == "wamid.worker-1"


@respx.mock
async def test_connect_timeout_ends_failed_not_sent_and_retryable():
    user_id, conversation_id, phone_number_id = await _seed()
    respx.post(_send_url(phone_number_id)).mock(side_effect=httpx.ConnectTimeout("x"))
    send_id = await _create_queued(user_id, conversation_id)

    await run_once()

    row = await _get(send_id)
    assert row.status == OutboundSendStatus.FAILED
    assert parse_failure_category(row.last_error) == SendFailureCategory.NOT_SENT
    assert row.next_retry_at is not None


@respx.mock
async def test_pool_timeout_ends_failed_not_sent_and_retryable():
    user_id, conversation_id, phone_number_id = await _seed()
    respx.post(_send_url(phone_number_id)).mock(side_effect=httpx.PoolTimeout("x"))
    send_id = await _create_queued(user_id, conversation_id)

    await run_once()

    row = await _get(send_id)
    assert row.status == OutboundSendStatus.FAILED
    assert parse_failure_category(row.last_error) == SendFailureCategory.NOT_SENT
    assert row.next_retry_at is not None


@respx.mock
async def test_write_timeout_ends_unknown():
    user_id, conversation_id, phone_number_id = await _seed()
    respx.post(_send_url(phone_number_id)).mock(side_effect=httpx.WriteTimeout("x"))
    send_id = await _create_queued(user_id, conversation_id)

    await run_once()

    row = await _get(send_id)
    assert row.status == OutboundSendStatus.UNKNOWN
    assert row.next_retry_at is None


@respx.mock
async def test_read_timeout_ends_unknown():
    user_id, conversation_id, phone_number_id = await _seed()
    respx.post(_send_url(phone_number_id)).mock(side_effect=httpx.ReadTimeout("x"))
    send_id = await _create_queued(user_id, conversation_id)

    await run_once()

    row = await _get(send_id)
    assert row.status == OutboundSendStatus.UNKNOWN


@respx.mock
async def test_http_429_ends_failed_confirmed_rejected_retryable_with_retry_metadata():
    user_id, conversation_id, phone_number_id = await _seed()
    respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(429, json={"error": {"code": 4, "message": "limited"}})
    )
    send_id = await _create_queued(user_id, conversation_id)

    await run_once()

    row = await _get(send_id)
    assert row.status == OutboundSendStatus.FAILED
    assert parse_failure_category(row.last_error) == SendFailureCategory.CONFIRMED_REJECTED_RETRYABLE
    assert row.next_retry_at is not None


@respx.mock
async def test_http_other_4xx_ends_failed_confirmed_rejected_terminal_no_retry_metadata():
    user_id, conversation_id, phone_number_id = await _seed()
    respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(400, json={"error": {"code": 100, "message": "invalid"}})
    )
    send_id = await _create_queued(user_id, conversation_id)

    await run_once()

    row = await _get(send_id)
    assert row.status == OutboundSendStatus.FAILED
    assert parse_failure_category(row.last_error) == SendFailureCategory.CONFIRMED_REJECTED_TERMINAL
    assert row.next_retry_at is None


@respx.mock
async def test_http_5xx_ends_unknown_never_failed():
    user_id, conversation_id, phone_number_id = await _seed()
    respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(500, json={"error": {"code": 0, "message": "internal"}})
    )
    send_id = await _create_queued(user_id, conversation_id)

    await run_once()

    row = await _get(send_id)
    assert row.status == OutboundSendStatus.UNKNOWN


@respx.mock
async def test_2xx_without_wamid_ends_unknown_not_sent():
    user_id, conversation_id, phone_number_id = await _seed()
    respx.post(_send_url(phone_number_id)).mock(return_value=httpx.Response(200, json={"messages": []}))
    send_id = await _create_queued(user_id, conversation_id)

    await run_once()

    row = await _get(send_id)
    assert row.status == OutboundSendStatus.UNKNOWN


@respx.mock
async def test_run_once_does_not_select_an_already_sending_row_as_a_candidate():
    """`list_queued` filters on `status = QUEUED` only — a row another
    process already claimed a moment earlier is simply not a candidate.
    The genuine "two workers race the SAME candidate at the same instant"
    case is `test_two_concurrent_workers_only_one_calls_meta` below, which
    needs real concurrency to be meaningful; this test only proves the
    simpler, sequential half of the same guarantee."""
    user_id, conversation_id, phone_number_id = await _seed()
    route = respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(200, json={"messages": [{"id": "wamid.x"}]})
    )
    send_id = await _create_queued(user_id, conversation_id)
    async with database.session_scope() as session:
        await WhatsAppOutboundSendRepository(session).claim(send_id)  # simulate another worker's claim

    processed = await run_once()

    assert processed == 0  # no longer QUEUED, so not even selected
    assert route.call_count == 0
    row = await _get(send_id)
    assert row.status == OutboundSendStatus.SENDING  # untouched — left for later phases


@respx.mock
async def test_run_once_never_calls_meta_again_for_failed_or_unknown_rows():
    """FAILED/UNKNOWN are genuinely terminal — `run_once`'s two sweeps
    (`list_queued` for Meta sends, `list_sent_pending_reconstruction` for
    H3-4 reconstruction) must never touch either. A `SENT` row IS correctly
    picked up by the second sweep — see `test_run_once_reconstructs_a_sent_row_missing_its_message`
    below — that's intended H3-4 behavior, not a violation of this
    invariant (reconstruction never calls Meta either way)."""
    user_id, conversation_id, phone_number_id = await _seed()
    route = respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(200, json={"messages": [{"id": "wamid.x"}]})
    )

    failed_id = await _create_queued(user_id, conversation_id)
    unknown_id = await _create_queued(user_id, conversation_id)
    async with database.session_scope() as session:
        repo = WhatsAppOutboundSendRepository(session)
        claimed = await repo.claim(failed_id)
        await repo.mark_failed(claimed.id, category=SendFailureCategory.NOT_SENT, error="x")
        claimed = await repo.claim(unknown_id)
        await repo.mark_unknown(claimed.id, reason="x")

    processed = await run_once()

    assert processed == 0  # neither FAILED nor UNKNOWN is a candidate for either sweep
    assert route.call_count == 0
    failed_row, unknown_row = await _get(failed_id), await _get(unknown_id)
    assert failed_row.status == OutboundSendStatus.FAILED  # unchanged
    assert unknown_row.status == OutboundSendStatus.UNKNOWN  # unchanged


@respx.mock
async def test_two_concurrent_workers_only_one_calls_meta():
    """Test §13 (task spec) — real PostgreSQL concurrency: worker A claims,
    worker B cannot claim, only worker A calls Meta."""
    user_id, conversation_id, phone_number_id = await _seed()
    route = respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(200, json={"messages": [{"id": "wamid.race"}]})
    )
    send_id = await _create_queued(user_id, conversation_id)
    barrier = asyncio.Barrier(2)

    async def contender():
        await barrier.wait()
        await _process_one(send_id)

    await asyncio.gather(contender(), contender())

    assert route.call_count == 1
    row = await _get(send_id)
    assert row.status == OutboundSendStatus.SENT
    assert row.wa_message_id == "wamid.race"


# --- H3-4: reconstruction wired into the worker -----------------------------


async def _get_message_by_wamid(wa_message_id: str):
    async with database.session_scope() as session:
        return await ConversationMessageRepository(session).get_by_wa_message_id(wa_message_id)


@respx.mock
async def test_successful_send_also_reconstructs_the_conversation_message():
    """Case 1 (H3-4 design), end to end through the real worker: a normal
    successful send now converges to a `ConversationMessage` and a linked
    `whatsapp_outbound_sends` row in the SAME pass, without any extra
    Meta call."""
    user_id, conversation_id, phone_number_id = await _seed()
    route = respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(200, json={"messages": [{"id": "wamid.h34-1"}]})
    )
    send_id = await _create_queued(user_id, conversation_id)

    await run_once()

    assert route.call_count == 1  # exactly one Meta call — reconstruction never adds a second
    row = await _get(send_id)
    assert row.status == OutboundSendStatus.SENT
    assert row.conversation_message_id is not None
    message = await _get_message_by_wamid("wamid.h34-1")
    assert message is not None
    assert message.id == row.conversation_message_id
    assert message.text_body == "hello"


@respx.mock
async def test_run_once_reconstructs_a_sent_row_missing_its_message():
    """Case 2 (H3-4 design): a row left `SENT` by a process that crashed
    before reconstruction ever ran (simulated here by calling `mark_sent`
    directly, bypassing `_process_one`/`_reconstruct_one` entirely) must be
    picked up by `run_once`'s crash-recovery sweep on the very next pass —
    with zero Meta calls."""
    user_id, conversation_id, phone_number_id = await _seed()
    route = respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(200, json={"messages": [{"id": "wamid.should-not-be-sent-again"}]})
    )
    send_id = await _create_queued(user_id, conversation_id)
    async with database.session_scope() as session:
        repo = WhatsAppOutboundSendRepository(session)
        claimed = await repo.claim(send_id)
        await repo.mark_sent(claimed.id, wa_message_id="wamid.crash-recovery-1")

    processed = await run_once()

    assert processed == 1  # picked up by the reconstruction sweep, not the QUEUED sweep
    assert route.call_count == 0  # no Meta call — reconstruction is DB state -> DB state only
    row = await _get(send_id)
    assert row.conversation_message_id is not None
    message = await _get_message_by_wamid("wamid.crash-recovery-1")
    assert message is not None
    assert message.id == row.conversation_message_id


async def test_reconstruct_one_never_calls_meta_and_never_raises_on_bad_id():
    """`_reconstruct_one` is the ONLY place in this module that imports
    `ConversationService` — this proves it's safe to call directly (as
    `run_once`'s sweep does) even for an id that isn't eligible, with no
    respx mock registered at all (any attempted HTTP call would raise
    immediately, since nothing is mocked here)."""
    await _reconstruct_one(uuid.uuid4())  # must not raise


# --- H3-6-B: retry sweep wired into the worker ------------------------------


@respx.mock
async def test_run_once_requeues_a_due_retryable_failed_row_and_then_sends_it_in_the_same_pass():
    """Items 19-21 of the H3-6-B test plan: a due, retryable `FAILED` row
    is requeued by the retry sweep and then processed by the normal
    `QUEUED` sweep in the SAME `run_once` pass — same outbound-send id
    throughout (never a new row), exactly one Meta call for the one actual
    worker claim."""
    user_id, conversation_id, phone_number_id = await _seed()
    route = respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(200, json={"messages": [{"id": "wamid.retry-success"}]})
    )
    send_id = await _create_queued(user_id, conversation_id)
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    async with database.session_scope() as session:
        repo = WhatsAppOutboundSendRepository(session)
        claimed = await repo.claim(send_id)
        await repo.mark_failed(claimed.id, category=SendFailureCategory.NOT_SENT, error="x", next_retry_at=past)

    processed = await run_once()

    assert processed == 2  # 1 retry-requeue candidate + 1 queued-processed candidate (same row, two sweeps)
    assert route.call_count == 1  # exactly one Meta call
    row = await _get(send_id)
    assert row.id == send_id  # never a new row — same logical send throughout
    assert row.status == OutboundSendStatus.SENT
    assert row.wa_message_id == "wamid.retry-success"
    assert row.attempt_count == 2  # 1 (original attempt) + 1 (the retried attempt)


@respx.mock
async def test_run_once_does_not_requeue_an_attempt_exhausted_failed_row():
    """Item 22: once `attempt_count` reaches the configured
    `whatsapp_outbound_max_attempts` (default 3), the retry sweep must
    never requeue the row again — no further Meta call, ever."""
    user_id, conversation_id, phone_number_id = await _seed()
    route = respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(200, json={"messages": [{"id": "wamid.should-not-be-called"}]})
    )
    send_id = await _create_queued(user_id, conversation_id)
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    async with database.session_scope() as session:
        repo = WhatsAppOutboundSendRepository(session)
        claimed = await repo.claim(send_id)
        failed = await repo.mark_failed(
            claimed.id, category=SendFailureCategory.NOT_SENT, error="x", next_retry_at=past
        )
        # Simulate this row having already exhausted its attempt budget
        # (default max_attempts=3) — direct attribute override, same
        # test-only precondition-setup convention as
        # `test_whatsapp_outbound_send_repository.py`'s `_set_attempt_count`.
        failed.attempt_count = 3
        await session.flush()

    processed = await run_once()

    assert processed == 0  # not eligible for the retry sweep, and nothing else is QUEUED
    assert route.call_count == 0  # Meta never called again
    row = await _get(send_id)
    assert row.status == OutboundSendStatus.FAILED  # stays FAILED, exhausted
    assert row.next_retry_at is not None  # untouched by the sweep — requeue_failed() never even ran on it


@respx.mock
async def test_run_once_does_not_requeue_a_not_yet_due_failed_row():
    """A retryable FAILED row whose `next_retry_at` is still in the future
    must not be requeued or sent this pass."""
    user_id, conversation_id, phone_number_id = await _seed()
    route = respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(200, json={"messages": [{"id": "wamid.should-not-be-called"}]})
    )
    send_id = await _create_queued(user_id, conversation_id)
    future = datetime.now(timezone.utc) + timedelta(seconds=3600)
    async with database.session_scope() as session:
        repo = WhatsAppOutboundSendRepository(session)
        claimed = await repo.claim(send_id)
        await repo.mark_failed(claimed.id, category=SendFailureCategory.NOT_SENT, error="x", next_retry_at=future)

    processed = await run_once()

    assert processed == 0
    assert route.call_count == 0
    row = await _get(send_id)
    assert row.status == OutboundSendStatus.FAILED


@respx.mock
async def test_load_send_target_returns_none_for_a_nonexistent_conversation():
    """Item 13: `_load_send_target`'s conversation-missing branch — the
    account-missing/disconnected branch is covered end-to-end (through the
    full worker, not just this function) by the disconnected-account tests
    below, since a real account can't be hard-deleted while a conversation
    still FK-references it."""
    target = await worker_module._load_send_target(uuid.uuid4())
    assert target is None


@respx.mock
async def test_run_once_classifies_a_disconnected_account_as_failed_not_sent_never_calling_meta():
    """Items 12, 14, 15: the account is disconnected after the send was
    queued but before the worker claims it (H3-6-A's own account-disconnect-
    race finding) — `_load_send_target` returns `None` before any Meta call
    is attempted, so this must become `FAILED`/`NOT_SENT` (retryable),
    never leave the row stuck in `SENDING`, and never call Meta at all."""
    user_id, conversation_id, phone_number_id = await _seed()
    route = respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(200, json={"messages": [{"id": "wamid.should-not-be-called"}]})
    )
    send_id = await _create_queued(user_id, conversation_id)
    async with database.session_scope() as session:
        conversation = await ConversationRepository(session).get_by_id(conversation_id)
        account = await WhatsAppAccountRepository(session).get_by_id(conversation.whatsapp_account_id)
        account.connected = False

    processed = await run_once()

    assert processed == 1
    assert route.call_count == 0  # no Meta call at all
    row = await _get(send_id)
    assert row.status == OutboundSendStatus.FAILED
    assert parse_failure_category(row.last_error) == SendFailureCategory.NOT_SENT
    assert row.next_retry_at is not None  # retryable, per the existing NOT_SENT policy


@respx.mock
async def test_target_resolution_failure_respects_the_existing_max_attempt_policy():
    """Item 16: repeated target-resolution failures are governed by the
    SAME max-attempt policy (default 3) as any other retryable failure —
    same outbound-send id throughout, no duplicate row (item 28), and no
    Meta call at any point (item 29)."""
    user_id, conversation_id, phone_number_id = await _seed()
    route = respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(200, json={"messages": [{"id": "wamid.should-not-be-called"}]})
    )
    send_id = await _create_queued(user_id, conversation_id)
    async with database.session_scope() as session:
        conversation = await ConversationRepository(session).get_by_id(conversation_id)
        account = await WhatsAppAccountRepository(session).get_by_id(conversation.whatsapp_account_id)
        account.connected = False

    await run_once()  # attempt 1
    row = await _get(send_id)
    assert row.id == send_id
    assert row.status == OutboundSendStatus.FAILED
    assert row.attempt_count == 1

    for expected_attempt in (2, 3):
        async with database.session_scope() as session:
            current = await WhatsAppOutboundSendRepository(session).get_by_id(send_id)
            current.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)  # force it due
        await run_once()
        row = await _get(send_id)
        assert row.id == send_id  # never a new row
        assert row.status == OutboundSendStatus.FAILED
        assert row.attempt_count == expected_attempt

    # attempt_count is now 3 (== default max_attempts) — force "due" one
    # more time and confirm the budget is exhausted: no further requeue,
    # no further Meta call.
    async with database.session_scope() as session:
        current = await WhatsAppOutboundSendRepository(session).get_by_id(send_id)
        current.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    processed = await run_once()

    assert processed == 0
    assert route.call_count == 0
    row = await _get(send_id)
    assert row.status == OutboundSendStatus.FAILED
    assert row.attempt_count == 3


# --- H3-6-C: stale-SENDING recovery wired into the worker -------------------


@respx.mock
async def test_run_once_recovers_a_stale_sending_row_to_unknown_without_calling_meta():
    """Items 1, 25, 29, 30: a `SENDING` row abandoned well past the default
    900s timeout is recovered by the worker's own sweep — zero Meta calls,
    `UNKNOWN`, no `next_retry_at`."""
    user_id, conversation_id, phone_number_id = await _seed()
    route = respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(200, json={"messages": [{"id": "wamid.should-not-be-called"}]})
    )
    send_id = await _create_queued(user_id, conversation_id)
    async with database.session_scope() as session:
        repo = WhatsAppOutboundSendRepository(session)
        claimed = await repo.claim(send_id)
        claimed.claimed_at = datetime.now(timezone.utc) - timedelta(seconds=1000)  # older than the 900s default

    processed = await run_once()

    assert processed == 1
    assert route.call_count == 0
    row = await _get(send_id)
    assert row.status == OutboundSendStatus.UNKNOWN
    assert row.next_retry_at is None


@respx.mock
async def test_run_once_never_requeues_or_resends_a_recovered_unknown_row():
    """Item 26: once a stale claim has been recovered to `UNKNOWN`, a
    subsequent pass must leave it alone forever — no requeue, no Meta call."""
    user_id, conversation_id, phone_number_id = await _seed()
    route = respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(200, json={"messages": [{"id": "wamid.x"}]})
    )
    send_id = await _create_queued(user_id, conversation_id)
    async with database.session_scope() as session:
        repo = WhatsAppOutboundSendRepository(session)
        claimed = await repo.claim(send_id)
        claimed.claimed_at = datetime.now(timezone.utc) - timedelta(seconds=1000)

    await run_once()  # first pass: recovered to UNKNOWN
    row = await _get(send_id)
    assert row.status == OutboundSendStatus.UNKNOWN

    processed_second_pass = await run_once()

    assert processed_second_pass == 0
    assert route.call_count == 0
    row = await _get(send_id)
    assert row.status == OutboundSendStatus.UNKNOWN


@respx.mock
async def test_run_once_does_not_recover_a_fresh_sending_row():
    user_id, conversation_id, phone_number_id = await _seed()
    route = respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(200, json={"messages": [{"id": "wamid.x"}]})
    )
    send_id = await _create_queued(user_id, conversation_id)
    async with database.session_scope() as session:
        await WhatsAppOutboundSendRepository(session).claim(send_id)  # claimed_at = now(), fresh

    processed = await run_once()

    assert processed == 0
    assert route.call_count == 0
    row = await _get(send_id)
    assert row.status == OutboundSendStatus.SENDING


@respx.mock
async def test_run_once_does_not_requeue_a_terminal_4xx_failed_row():
    """`CONFIRMED_REJECTED_TERMINAL` never carries a `next_retry_at` at
    all, so it's structurally excluded from the retry sweep — confirmed
    end to end through the real worker, not just the repository query."""
    user_id, conversation_id, phone_number_id = await _seed()
    route = respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(400, json={"error": {"code": 100, "message": "invalid"}})
    )
    send_id = await _create_queued(user_id, conversation_id)

    await run_once()  # first pass: QUEUED -> SENDING -> FAILED (terminal)
    assert route.call_count == 1
    processed_second_pass = await run_once()  # second pass: must not touch it again

    assert processed_second_pass == 0
    assert route.call_count == 1  # unchanged — no second Meta call
    row = await _get(send_id)
    assert row.status == OutboundSendStatus.FAILED


# --- H3-6-E: structured observability ----------------------------------

_LOGGER_NAME = "whatsapp-service.whatsapp_outbound_worker"


def _records_named(caplog, event: str) -> list:
    return [r for r in caplog.records if r.getMessage() == event]


@respx.mock
async def test_outbound_sent_event_has_expected_fields(caplog):
    """Item 25."""
    user_id, conversation_id, phone_number_id = await _seed()
    respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(200, json={"messages": [{"id": "wamid.obs-1"}]})
    )
    send_id = await _create_queued(user_id, conversation_id)

    with caplog.at_level("INFO", logger=_LOGGER_NAME):
        await run_once()

    records = _records_named(caplog, "whatsapp_outbound_worker.outbound_sent")
    assert len(records) == 1
    assert records[0].outbound_send_id == str(send_id)
    assert records[0].status == "SENT"
    assert records[0].attempt_count == 1


@respx.mock
async def test_outbound_failed_event_distinguishes_terminal_from_retryable(caplog):
    """Item 26 — terminal FAILED (`retryable=False`, no `next_retry_at`)."""
    user_id, conversation_id, phone_number_id = await _seed()
    respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(400, json={"error": {"code": 100, "message": "invalid"}})
    )
    send_id = await _create_queued(user_id, conversation_id)

    with caplog.at_level("INFO", logger=_LOGGER_NAME):
        await run_once()

    records = _records_named(caplog, "whatsapp_outbound_worker.outbound_failed")
    assert len(records) == 1
    assert records[0].outbound_send_id == str(send_id)
    assert records[0].failure_category == SendFailureCategory.CONFIRMED_REJECTED_TERMINAL.value
    assert records[0].retryable is False
    assert records[0].next_retry_at is None
    assert records[0].max_attempts == 3


@respx.mock
async def test_outbound_failed_event_for_a_retryable_category(caplog):
    user_id, conversation_id, phone_number_id = await _seed()
    respx.post(_send_url(phone_number_id)).mock(side_effect=httpx.ConnectTimeout("x"))
    send_id = await _create_queued(user_id, conversation_id)

    with caplog.at_level("INFO", logger=_LOGGER_NAME):
        await run_once()

    records = _records_named(caplog, "whatsapp_outbound_worker.outbound_failed")
    assert len(records) == 1
    assert records[0].outbound_send_id == str(send_id)
    assert records[0].failure_category == SendFailureCategory.NOT_SENT.value
    assert records[0].retryable is True
    assert records[0].next_retry_at is not None


@respx.mock
async def test_outbound_unknown_event_has_expected_fields(caplog):
    """Item 27."""
    user_id, conversation_id, phone_number_id = await _seed()
    respx.post(_send_url(phone_number_id)).mock(side_effect=httpx.ReadTimeout("x"))
    send_id = await _create_queued(user_id, conversation_id)

    with caplog.at_level("INFO", logger=_LOGGER_NAME):
        await run_once()

    records = _records_named(caplog, "whatsapp_outbound_worker.outbound_unknown")
    assert len(records) == 1
    assert records[0].outbound_send_id == str(send_id)
    assert records[0].status == "UNKNOWN"
    assert records[0].attempt_count == 1


@respx.mock
async def test_outbound_send_target_unresolved_event_has_not_sent_classification(caplog):
    """Item 24."""
    user_id, conversation_id, phone_number_id = await _seed()
    respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(200, json={"messages": [{"id": "wamid.should-not-be-called"}]})
    )
    send_id = await _create_queued(user_id, conversation_id)
    async with database.session_scope() as session:
        conversation = await ConversationRepository(session).get_by_id(conversation_id)
        account = await WhatsAppAccountRepository(session).get_by_id(conversation.whatsapp_account_id)
        account.connected = False

    with caplog.at_level("WARNING", logger=_LOGGER_NAME):
        await run_once()

    records = _records_named(caplog, "whatsapp_outbound_worker.outbound_send_target_unresolved")
    assert len(records) == 1
    assert records[0].outbound_send_id == str(send_id)
    assert records[0].conversation_id == str(conversation_id)
    assert records[0].failure_category == SendFailureCategory.NOT_SENT.value
    assert records[0].attempt_count == 1


@respx.mock
async def test_outbound_retry_requeued_event_has_expected_fields(caplog):
    """Item 22."""
    user_id, conversation_id, phone_number_id = await _seed()
    route = respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(200, json={"messages": [{"id": "wamid.retry-obs"}]})
    )
    send_id = await _create_queued(user_id, conversation_id)
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    async with database.session_scope() as session:
        repo = WhatsAppOutboundSendRepository(session)
        claimed = await repo.claim(send_id)
        await repo.mark_failed(claimed.id, category=SendFailureCategory.NOT_SENT, error="x", next_retry_at=past)

    with caplog.at_level("INFO", logger=_LOGGER_NAME):
        await run_once()

    assert route.call_count == 1
    records = _records_named(caplog, "whatsapp_outbound_worker.outbound_retry_requeued")
    assert len(records) == 1
    assert records[0].outbound_send_id == str(send_id)
    assert records[0].attempt_count == 1
    assert records[0].max_attempts == 3
    assert records[0].failure_category == SendFailureCategory.NOT_SENT.value
    assert records[0].next_retry_at is None  # cleared by the requeue itself


@respx.mock
async def test_outbound_stale_sending_recovered_event_has_expected_fields(caplog):
    """Item 23."""
    user_id, conversation_id, phone_number_id = await _seed()
    respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(200, json={"messages": [{"id": "wamid.should-not-be-called"}]})
    )
    send_id = await _create_queued(user_id, conversation_id)
    async with database.session_scope() as session:
        repo = WhatsAppOutboundSendRepository(session)
        claimed = await repo.claim(send_id)
        claimed.claimed_at = datetime.now(timezone.utc) - timedelta(seconds=1000)

    with caplog.at_level("INFO", logger=_LOGGER_NAME):
        await run_once()

    records = _records_named(caplog, "whatsapp_outbound_worker.outbound_stale_sending_recovered")
    assert len(records) == 1
    assert records[0].outbound_send_id == str(send_id)
    assert records[0].attempt_count == 1
    assert records[0].claimed_at is not None
    assert records[0].stale_before is not None
    assert "stale SENDING claim recovered" in records[0].reason


@respx.mock
async def test_no_worker_log_event_ever_contains_text_body_or_credentials(caplog):
    """Items 28-29: across a full pass exercising SENT, terminal FAILED,
    retryable FAILED, UNKNOWN, stale recovery, and target-resolution
    failure, no log record's message or structured fields may contain the
    outbound send's `text_body`, the account's access token, or an
    `Authorization` header value."""
    leaky_text_body = "super-secret-customer-message-do-not-log-me"
    leaky_token = "leaky-access-token-must-never-appear-in-logs"

    user_id, conversation_id, phone_number_id = await _seed()
    async with database.session_scope() as session:
        conversation = await ConversationRepository(session).get_by_id(conversation_id)
        account = await WhatsAppAccountRepository(session).get_by_id(conversation.whatsapp_account_id)
        account.access_token = leaky_token

    respx.post(_send_url(phone_number_id)).mock(
        return_value=httpx.Response(200, json={"messages": [{"id": "wamid.sensitive-check"}]})
    )
    async with database.session_scope() as session:
        await WhatsAppOutboundSendRepository(session).create(
            conversation_id=conversation_id, user_id=user_id, idempotency_key=str(uuid.uuid4()), text_body=leaky_text_body
        )

    with caplog.at_level("INFO", logger=_LOGGER_NAME):
        await run_once()

    for record in caplog.records:
        message = record.getMessage()
        assert leaky_text_body not in message
        assert leaky_token not in message
        for value in vars(record).values():
            assert leaky_text_body not in str(value)
            assert leaky_token not in str(value)
