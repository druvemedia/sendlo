"""H3-3 — the WhatsApp outbound worker: the only thing that turns a durable
`whatsapp_outbound_sends` row (`status=QUEUED`) into an actual Meta Graph API
call, and records the outcome back onto that same row. Extended in H3-6-B
with a bounded automatic-retry sweep for the two retryable `FAILED`
categories — see the retry sweep's own functions/docstrings below, and
`WhatsAppOutboundSendRepository.requeue_failed`'s docstring for the atomic
transition itself. Extended in H3-6-C with a bounded stale-`SENDING`
recovery sweep (an abandoned claim is recovered to `UNKNOWN`, never
requeued) and with proper `NOT_SENT`/`FAILED` classification for a
target-resolution failure discovered strictly before any Meta call is
attempted — see `_recover_one` and `_process_one`'s own docstrings below.
Extended in H3-6-E with structured, per-outcome logging (`outbound_sent`/
`outbound_failed`/`outbound_unknown` in `_record_outcome`, renamed/enriched
`outbound_retry_requeued`/`outbound_stale_sending_recovered`/
`outbound_send_target_unresolved` events, and a gated pass-level
`run_once_summary`) and with the customer-facing, purely DB-backed status
endpoint `GET /whatsapp/conversations/{conversation_id}/outbound/{outbound_send_id}`
(`app/api/v1/conversations.py`) — no new metrics framework, no Meta call
anywhere in that endpoint, and no change to the state machine itself.

Runs as its own process (see `__main__` below / the
`whatsapp-outbound-worker` service in docker-compose), separate from the API
process — same reasoning as every other worker in this codebase: a slow or
misbehaving Meta call must never affect anything else, and vice versa. Same
`run_once`/`run_forever` poll shape as `webhook-service/app/workers/outbox_worker.py`,
`review-service/app/workers/review_event_publisher.py`, and
`instagram-service/app/workers/dm_delivery_worker.py`.

**Deliberately NOT copying `instagram-service`'s `dm_delivery_worker.py`
outcome-recording gap** (found during the H3 design audit): that worker
calls Meta and only writes an outcome to `message_deliveries` *after* Meta
responds, with no intermediate "claimed" state — a crash between Meta
accepting the DM and that write leaves the row `PENDING`, and the next poll
sends it again. This worker instead always transitions `QUEUED -> SENDING`
via `WhatsAppOutboundSendRepository.claim()` — a distinct, committed,
atomic step — *before* ever calling Meta, so a crash after that point
leaves the row `SENDING` (see `run_once`'s docstring for exactly what
happens next: nothing, in this phase).

**H3 boundaries this worker respects, precisely:**

- Only `QUEUED` rows are ever attempted against Meta (`list_queued`) —
  never `SENDING`, `SENT`, `FAILED`, or `UNKNOWN` directly. As of H3-6-B, a
  `FAILED` row CAN re-enter `QUEUED`, but only through the dedicated retry
  sweep below (`list_retry_due`/`requeue_failed`) — never as a side effect
  of `list_queued`/`_process_one` themselves, and only for the two
  approved-retryable categories (`NOT_SENT`, `CONFIRMED_REJECTED_RETRYABLE`),
  only when due (`next_retry_at <= now`), and only while
  `attempt_count < whatsapp_outbound_max_attempts`.
- As of H3-6-C, a `SENDING` row CAN leave that status without ever having
  been the one being actively processed THIS pass — the stale-recovery
  sweep (`list_stale_sending`/`recover_stale_sending`) transitions an
  abandoned claim (`claimed_at` older than
  `whatsapp_outbound_sending_stale_timeout_seconds`) straight to `UNKNOWN`.
  NEVER to `QUEUED` — `claimed_at` alone cannot prove whether the Meta call
  was ever transmitted or accepted before the claiming worker died, so
  requeuing it would risk a duplicate send exactly the way retrying a
  genuine `UNKNOWN` would. `UNKNOWN` itself remains fully terminal —
  nothing anywhere in this worker ever reads, retries, or otherwise acts on
  an `UNKNOWN` row again, whether it got there via `mark_unknown` or via
  stale-`SENDING` recovery.
- The outcome taxonomy (`NOT_SENT` / `CONFIRMED_REJECTED_RETRYABLE` /
  `CONFIRMED_REJECTED_TERMINAL` / `AMBIGUOUS`) is applied exactly as the
  approved H3 design doc defines it — see `_classify_send_failure`'s own
  docstring for how each case is actually distinguished from
  `WhatsAppClient`'s coarser public exception types without changing that
  shared client at all.
- A `2xx` response without a usable `wamid` is `AMBIGUOUS`, never `SENT`.
- **H3-4**: once a row is durably `SENT`, this worker's OWN job (Meta send
  -> durable outbound outcome) is already done — reconstructing the
  corresponding `conversation_messages` row + realtime event is a
  DELIBERATELY separate responsibility, owned by
  `ConversationService.reconstruct_outbound_message` (never Meta-calling,
  never touched by anything in this file except by calling it). This
  worker triggers it two ways, both idempotent and thus safe to overlap:
  immediately after its own successful `mark_sent` (the fast path, same
  pass), and via `list_sent_pending_reconstruction` every subsequent pass
  (the crash-recovery path, for a `SENT` row a prior process died before
  reconstructing).
- Rows are created by `ConversationService.queue_outbound_send`, behind
  `POST /whatsapp/conversations/{id}/messages`. The older `send_reply` path
  does not use them and is not reachable from any route.
"""

import asyncio
import contextlib
import time
import uuid
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as SATimeoutError

from app.core.account_restriction import restriction_gate
from app.core.config import Settings, get_settings
from app.core.redis import redis_client
from app.core.whatsapp_client import whatsapp_client
from app.db.session import database
from app.models.enums import RETRYABLE_SEND_FAILURE_CATEGORIES, OutboundSendStatus, SendFailureCategory
from app.models.whatsapp_outbound_send import WhatsAppOutboundSend
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.repositories.whatsapp_outbound_send_repository import (
    WhatsAppOutboundSendRepository,
    parse_failure_category,
)
from app.services.account_health import check_due_accounts
from app.services.conversation_service import ConversationService
from app.services.readiness import OUTBOUND_WORKER, reporting_health
from app.services.realtime_publisher import publish_event
from app.services.whatsapp_client import (
    PERMANENT_ERROR_CODES,
    RATE_LIMIT_ERROR_CODES,
    WhatsAppCredentialsInvalidError,
    meta_error_code,
)
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.logging.privacy import message_ref, stored_error_text
from sendlo_shared.utils import capped_exponential_backoff_seconds
from sendlo_shared.worker_shutdown import run_worker, shutdown_requested, shutdown_sleep, until_shutdown

logger = get_logger("whatsapp-service.whatsapp_outbound_worker")

# H3-7-B — the ONLY exception family a persistence-retry attempt (see
# `_persist_outcome_with_retry`) is ever allowed to swallow and retry:
# SQLAlchemy's own wrappers for a lost/refused DB connection
# (`OperationalError`/`InterfaceError`, PEP 249's own categories for
# "the database's operation, not the query" and "the interface, not the
# database" respectively — asyncpg disconnects surface as one of these)
# and a connection-pool checkout timeout (`sqlalchemy.exc.TimeoutError`,
# aliased on import to avoid colliding with the builtin). Deliberately
# NOT `IntegrityError` (a constraint violation is deterministic — retrying
# it reproduces the identical failure, never fixes it) and NOT bare
# `Exception` (a programming bug must never be silently retried into
# looking like a transient blip). No existing narrower convention exists
# elsewhere in this codebase for "transient DB exception" (checked), so
# this is the safest standard SQLAlchemy/DBAPI hierarchy available,
# documented here rather than invented ad hoc at each call site.
_TRANSIENT_DB_EXCEPTIONS: tuple[type[Exception], ...] = (OperationalError, InterfaceError, SATimeoutError)

# H3-7-B — a short, FLAT delay between persistence-retry attempts.
# Deliberately NOT `capped_exponential_backoff_seconds` (that function is
# the 60s-base Meta-delivery backoff — a completely different concern: this
# delay exists only to let a transient DB connection/pool blip pass, not to
# respect any external rate limit, and must never make the worker visibly
# stall) and deliberately not itself configurable — this is an
# implementation-detail delay, not a tunable policy the way
# `whatsapp_outbound_outcome_persist_max_attempts` is.
_OUTCOME_PERSIST_RETRY_DELAY_SECONDS = 0.1

# Meta's codes for a token or permission problem, whatever the HTTP status.
_CREDENTIAL_ERROR_CODES = frozenset({0, 3, 10, 190})

# How often to look for accounts whose connection check is due (WA-3).
_ACCOUNT_CHECK_POLL_SECONDS = 30.0


@dataclass(frozen=True)
class _ClassifiedFailure:
    """The result of classifying a failed Meta call. `category=None` means
    the outcome is AMBIGUOUS — `mark_unknown` must be used, never
    `mark_failed` (see `SendFailureCategory`'s own docstring for why an
    ambiguous outcome has no category at all)."""

    category: SendFailureCategory | None
    message: str


def _classify_send_failure(exc: Exception) -> _ClassifiedFailure:
    """Maps an exception raised by `WhatsAppClient.send_text_message` onto
    the approved H3 taxonomy.

    `WhatsAppClient`'s own public exception types are coarse on purpose —
    `WhatsAppCredentialsInvalidError` (401/403 without a rate-limit code) and `ExternalServiceException`
    (everything else, both HTTP-status and transport failures) — but every
    `raise ... from exc` in that client (both branches, both exception
    types) preserves the ORIGINAL httpx exception as Python's standard
    `__cause__` exception-chaining attribute. This function reads `__cause__`
    to recover the fine-grained distinction the H3 taxonomy actually needs
    (a specific status code, or a specific timeout subtype), WITHOUT
    `WhatsAppClient` itself needing to change at all — its own behavior,
    used elsewhere (the manual-reply `send_reply` path), is completely
    unaffected.

    Governing principle (per the approved design): automatic retry is safe
    ONLY with positive evidence Meta did not accept the message. Every
    branch below either has that positive evidence (`NOT_SENT`,
    `CONFIRMED_REJECTED_*`) or is conservatively AMBIGUOUS — including any
    exception shape this function doesn't specifically recognize, which
    falls through to the final `return` rather than being guessed at.
    """
    if isinstance(exc, WhatsAppCredentialsInvalidError):
        # 401/403 — Meta explicitly rejected the credentials/permissions.
        # Definite, non-ambiguous, and will fail identically on retry.
        return _ClassifiedFailure(SendFailureCategory.CONFIRMED_REJECTED_TERMINAL, f"credentials rejected: {exc}")

    if isinstance(exc, ExternalServiceException):
        cause = exc.__cause__
        if isinstance(cause, httpx.HTTPStatusError):
            status = cause.response.status_code
            code = meta_error_code(cause.response)
            if 400 <= status < 500 and (
                code in RATE_LIMIT_ERROR_CODES or (status == 429 and code not in PERMANENT_ERROR_CODES)
            ):
                # CONFIRMED_REJECTED_RETRYABLE — Meta rejected on rate
                # limit, not on message content. Meta's error code decides:
                # rate limits can arrive as HTTP 400, and a permanent code
                # stays permanent even on a 429. Limited to 4xx: a 5xx is
                # still no proof that the message was not accepted.
                return _ClassifiedFailure(
                    SendFailureCategory.CONFIRMED_REJECTED_RETRYABLE, f"HTTP {status}: {exc}"
                )
            if 400 <= status < 500:
                # CONFIRMED_REJECTED_TERMINAL — any other 4xx (validation,
                # permissions, etc.) will fail identically on retry.
                return _ClassifiedFailure(
                    SendFailureCategory.CONFIRMED_REJECTED_TERMINAL, f"HTTP {status}: {exc}"
                )
            # 5xx (and any other unexpected status) — Meta's own response
            # pipeline failed, which is NOT positive evidence its ingestion
            # pipeline didn't already accept the message. AMBIGUOUS, per
            # the approved design's explicit correction — never FAILED.
            return _ClassifiedFailure(None, f"HTTP {status} (ambiguous — see H3 design doc): {exc}")

        if isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
            # NOT_SENT — no connection was ever established (ConnectError:
            # refused, DNS or TLS setup failure; ConnectTimeout)
            # or never even obtained from the pool (PoolTimeout). No bytes
            # of the request ever reached Meta.
            return _ClassifiedFailure(SendFailureCategory.NOT_SENT, f"{type(cause).__name__}: {exc}")

        # httpx.WriteTimeout, httpx.ReadTimeout, or any other transport
        # error (a dropped connection after transmission began, etc.) —
        # deliberately treated identically and conservatively: none of
        # these prove Meta did NOT receive/process the request. Per the
        # approved design's explicit correction, WriteTimeout is NOT
        # NOT_SENT.
        cause_name = type(cause).__name__ if cause is not None else "unknown transport error"
        return _ClassifiedFailure(None, f"{cause_name} (ambiguous — see H3 design doc): {exc}")

    # An exception type this function doesn't specifically recognize —
    # never guess. Conservative default: AMBIGUOUS.
    return _ClassifiedFailure(None, f"unclassified error (treated as ambiguous): {stored_error_text(exc)}")


@dataclass(frozen=True)
class _PersistAttemptResult:
    """H3-7-B: the outcome of `_persist_outcome_with_retry`, distinguishing
    three cases the caller (`_record_outcome`) must handle differently:

    - `row` is set: the write matched and the row now reflects it — either
      this attempt's own write succeeded, or (see
      `_persist_outcome_with_retry`'s own docstring) the state was already
      correctly established by an earlier attempt whose own success
      response was lost.
    - `row` is `None`, `exhausted` is `False`: the underlying `mark_*` call
      returned `None` on a CLEAN attempt — no exception at all, just zero
      rows matched (the row's status already changed under us, e.g. a
      concurrent stale-recovery). A real race, never a persistence failure,
      and therefore never retried — retrying a clean `None` would only
      observe the identical race result again.
    - `row` is `None`, `exhausted` is `True`: every bounded attempt raised
      one of `_TRANSIENT_DB_EXCEPTIONS`. The caller must NOT call Meta
      again and must NOT invent a different outcome — see `_record_outcome`
      and the H3-7 design's "what if all persistence retries fail" section.
    """

    row: WhatsAppOutboundSend | None
    exhausted: bool = False


async def _persist_outcome_with_retry(
    persist: Callable[[WhatsAppOutboundSendRepository], Coroutine[Any, Any, WhatsAppOutboundSend | None]],
    *,
    max_attempts: int,
) -> _PersistAttemptResult:
    """H3-7-B: runs `persist` — a call to one of `mark_sent`/`mark_failed`/
    `mark_unknown`, bound to whatever arguments the caller needs but NOT
    yet bound to a repository/session — up to `max_attempts` times,
    retrying ONLY on `_TRANSIENT_DB_EXCEPTIONS` (a lost/refused DB
    connection or a pool-checkout timeout). Never retries `IntegrityError`
    or any other exception — those propagate immediately, unretried, since
    H3-7 must never mask a genuine constraint violation or programming bug
    as if it were a transient blip.

    A BRAND NEW `database.session_scope()` (and therefore a brand new
    `WhatsAppOutboundSendRepository`) is opened for EVERY attempt — per the
    H3-7 design's explicit transaction rule, a session that raised
    mid-transaction is left in a failed state by SQLAlchemy and must never
    be reused; `session_scope()` already rolls it back and closes it on the
    way out of its own `async with` block before this function's `except`
    clause ever runs, so the next loop iteration is guaranteed to start
    completely fresh.

    This function NEVER calls `WhatsAppClient.send_text_message()` or
    anything Meta-facing — `persist` is a pure database write, so there is
    no code path by which retrying it could ever resend a Meta request.
    The short, FLAT `_OUTCOME_PERSIST_RETRY_DELAY_SECONDS` delay between
    attempts (NOT `capped_exponential_backoff_seconds`, a completely
    different concern — see that constant's own comment) exists only to
    let a transient connection/pool blip pass without materially stalling
    the worker.
    """
    last_exception: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            async with database.session_scope() as session:
                result = await persist(WhatsAppOutboundSendRepository(session))
            return _PersistAttemptResult(row=result)
        except _TRANSIENT_DB_EXCEPTIONS as exc:
            last_exception = exc
            if attempt < max_attempts:
                await asyncio.sleep(_OUTCOME_PERSIST_RETRY_DELAY_SECONDS)

    logger.error(
        "whatsapp_outbound_worker.outbound_outcome_persistence_failed",
        extra={
            "persistence_attempts": max_attempts,
            "exception_type": type(last_exception).__name__ if last_exception is not None else None,
        },
    )
    return _PersistAttemptResult(row=None, exhausted=True)


# Longer than one item can take: the Meta call has a 15 s limit for each of its phases.
_STALL_THRESHOLD_SECONDS = 180.0
_last_progress = time.monotonic()


def _mark_progress() -> None:
    global _last_progress
    _last_progress = time.monotonic()


async def _is_healthy() -> bool:
    """The database answers and the loop is moving. Without the second part a hung pass would look healthy."""
    if time.monotonic() - _last_progress > _STALL_THRESHOLD_SECONDS:
        return False
    return await database.check_connection()


async def _safe_item(
    coro: Coroutine[Any, Any, bool], *, operation: str, outbound_send_id: uuid.UUID
) -> bool:
    """H3-7-A: per-item exception isolation for a sweep's own worker
    coroutine (`_recover_one`/`_requeue_one`/`_process_one`) — an
    unexpected exception anywhere inside it (a bug, a DB blip
    `_persist_outcome_with_retry` doesn't already absorb, anything) is
    caught HERE, logged, and converted into `False` ("nothing happened for
    this item this pass"), rather than propagating up through `run_once()`
    and crashing `run_forever()`'s loop — which would otherwise abort every
    OTHER item still waiting in the same batch along with it.

    Deliberately narrow in scope: this wraps ONE item's own coroutine, not
    the whole sweep loop and not the whole `run_once()` pass — see the
    H3-7-A design's explicit rejection of a single `try/except` around the
    entire pass, which would preserve worker liveness but still abort every
    remaining item in that batch. `_reconstruct_one` already has its own
    internal `try/except` (H3-4) and is not wrapped again here.

    Never logs `text_body`, access tokens, or any credential — only
    identifiers and the exception's class name.
    """
    _mark_progress()
    try:
        return await coro
    except Exception as exc:  # noqa: BLE001 - must never abort the batch or crash the worker
        logger.exception(
            "whatsapp_outbound_worker.outbound_worker_item_failed",
            extra={
                "outbound_send_id": str(outbound_send_id),
                "operation": operation,
                "exception_type": type(exc).__name__,
            },
        )
        return False


def _extract_wa_message_id(response: dict) -> str | None:
    """Returns the wamid only if the 2xx response actually contains one.
    Per the approved design: a 2xx without a valid wamid is AMBIGUOUS, never
    SENT — this function returning `None` is the signal for that case.
    """
    try:
        messages = response["messages"]
        wa_message_id = messages[0]["id"]
    except (KeyError, IndexError, TypeError):
        return None
    return wa_message_id or None


async def _publish_state(send: WhatsAppOutboundSend) -> None:
    """Tell the owner's open inbox that this reply changed state (WA-3). Call it only after the commit. Never carries
    the message text or the error text; clients read those from REST."""
    await publish_event(
        redis_client,
        user_id=send.user_id,
        event_type="outbound_send.updated",
        data={
            "conversation_id": str(send.conversation_id),
            "outbound_send_id": str(send.id),
            "status": send.status.value,
            "next_retry_at": send.next_retry_at.isoformat() if send.next_retry_at else None,
            "updated_at": send.updated_at.isoformat(),
        },
    )


async def _request_account_check(phone_number_id: str, exc: Exception) -> None:
    """After Meta rejected the account's credentials, have them checked soon, so the owner sees why sending stopped."""
    cause = exc.__cause__
    code = meta_error_code(cause.response) if isinstance(cause, httpx.HTTPStatusError) else None
    if not isinstance(exc, WhatsAppCredentialsInvalidError) and code not in _CREDENTIAL_ERROR_CODES:
        return
    async with database.session_scope() as session:
        await WhatsAppAccountRepository(session).request_check(phone_number_id)


async def _claim(outbound_send_id: uuid.UUID) -> WhatsAppOutboundSend | None:
    """The claim, in its own short, immediately-committed transaction —
    never held open across the Meta call that follows (see module
    docstring / the design doc's transaction-boundary requirement)."""
    async with database.session_scope() as session:
        return await WhatsAppOutboundSendRepository(session).claim(outbound_send_id)


async def _load_send_target(conversation_id: uuid.UUID) -> tuple[str, str, str] | None:
    """A second short, read-only transaction: resolves the plain values
    (`access_token`, `phone_number_id`, `to`) needed for the Meta call,
    decrypting `access_token` while its row is still loaded (see
    `EncryptedString`). Returns `None` if the conversation is missing, the
    account is missing, or the account is disconnected — the conversation
    lookup happening first structurally shouldn't fail (a
    `whatsapp_outbound_sends` row's `conversation_id` is a real FK), but a
    worker must never assume a producer's invariant holds forever; the
    account being missing/disconnected is a real, expected case (H3-6-A's
    account-disconnect-race finding — the account can be disconnected any
    time between `queue_outbound_send`'s own check and this worker's claim).

    This entire function is a plain, read-only DB lookup — it never calls
    Meta, and every branch that can return `None` happens strictly before
    any Meta call could occur. That is exactly what makes `_process_one`'s
    handling of a `None` result here classifiable as `NOT_SENT` (H3-6-C) —
    positive evidence, not a guess — see its own docstring.
    """
    async with database.session_scope() as session:
        conversation = await ConversationRepository(session).get_by_id(conversation_id)
        if conversation is None or not conversation.contact_wa_id:
            return None
        account = await WhatsAppAccountRepository(session).get_by_id(conversation.whatsapp_account_id)
        if account is None or not account.connected:
            return None
        return account.access_token, account.phone_number_id, conversation.contact_wa_id


def _make_reconstruction_service(session) -> ConversationService:
    """H3-4: a `ConversationService` wired with `outbound_sends_repo` but
    deliberately WITHOUT `whatsapp_client` — `reconstruct_outbound_message`
    must never be even capable of calling Meta (see its own docstring and
    design requirement #4). `redis_client` is included so the realtime
    `message.created` event can actually publish, matching every other
    real (non-consumer-only) construction of this service.
    """
    return ConversationService(
        session=session,
        accounts_repo=WhatsAppAccountRepository(session),
        conversations_repo=ConversationRepository(session),
        messages_repo=ConversationMessageRepository(session),
        outbound_sends_repo=WhatsAppOutboundSendRepository(session),
        redis_client=redis_client,
    )


async def _reconstruct_one(outbound_send_id: uuid.UUID) -> bool:
    """H3-4: its own short, immediately-committed transaction — entirely
    separate from claim/Meta-call/outcome-recording. Never raises: a
    reconstruction failure (Case 7) must never be mistaken for a Meta
    outcome — the `SENT` row and its durable `wa_message_id` are already
    final and correct regardless of whether this succeeds; a failure here
    just means `list_sent_pending_reconstruction` will offer this same row
    again on the next pass. This is the ONLY place in this worker that
    imports/uses `ConversationService` — everything Meta-facing stays in
    `_process_one`/`_classify_send_failure` above, unchanged.

    H3-6-E: returns whether a `ConversationMessage` actually resulted
    (found-or-created), purely so `run_once`'s pass-level summary can count
    it — existing callers that ignore the return value are unaffected.
    """
    try:
        async with database.session_scope() as session:
            message = await _make_reconstruction_service(session).reconstruct_outbound_message(outbound_send_id)
        return message is not None
    except Exception:  # noqa: BLE001 - must never crash the worker loop or affect the SENT row's own state
        logger.exception(
            "whatsapp_outbound_worker.reconstruction_failed",
            extra={"outbound_send_id": str(outbound_send_id)},
        )
        return False


async def _get_outbound_send(outbound_send_id: uuid.UUID) -> WhatsAppOutboundSend | None:
    """A short, read-only transaction — used by `_record_outcome`'s
    idempotency check (H3-7-B) to tell an already-completed persistence
    retry apart from a genuine race, without needing the raw `UPDATE`'s own
    (possibly lost) result."""
    async with database.session_scope() as session:
        return await WhatsAppOutboundSendRepository(session).get_by_id(outbound_send_id)


def _log_persistence_race(
    *, outbound_send_id: uuid.UUID, outcome: str, attempt_count: int
) -> None:
    """H3-7-C: emitted whenever a `mark_*` call returns `None` on a CLEAN
    attempt (no exception at all) — the row changed state under us,
    discovered only after the fact. Never the same thing as
    `outbound_outcome_persistence_failed` (§`_persist_outcome_with_retry`),
    which means every attempt raised a transient exception; this means
    every attempt ran cleanly and simply found zero matching rows. The DB
    state is left exactly as whatever actually won the race — this log
    line exists purely so an operator can see that it happened, never to
    trigger any corrective action.
    """
    logger.warning(
        "whatsapp_outbound_worker.outbound_outcome_persistence_race",
        extra={
            "outbound_send_id": str(outbound_send_id),
            "expected_status": OutboundSendStatus.SENDING.value,
            "outcome": outcome,
            "attempt_count": attempt_count,
        },
    )


async def _persist_and_publish(
    persist: Callable[[WhatsAppOutboundSendRepository], Coroutine[Any, Any, WhatsAppOutboundSend | None]],
    *,
    max_attempts: int,
) -> _PersistAttemptResult:
    result = await _persist_outcome_with_retry(persist, max_attempts=max_attempts)
    if result.row is not None:
        await _publish_state(result.row)
    return result


async def _record_outcome(
    outbound_send_id: uuid.UUID,
    *,
    wa_message_id: str | None,
    failure: _ClassifiedFailure | None,
    attempt_count: int,
) -> None:
    """Persists the outcome, using `_persist_outcome_with_retry` (H3-7-B) so
    a transient DB/session exception while writing it doesn't silently
    drop an outcome Meta has already confirmed. Exactly one of
    `wa_message_id`/`failure` is meaningful; the caller (`_process_one`)
    never passes both.

    H3-6-B: `attempt_count` here is the CURRENT attempt's number (already
    incremented by `claim()` — e.g. `1` for the very first attempt). A
    `next_retry_at` is only ever computed while
    `attempt_count < whatsapp_outbound_max_attempts` — once the current
    attempt IS the last one the budget allows, the row must stay `FAILED`
    with `next_retry_at = NULL` (never scheduled for a retry that
    `requeue_failed`'s own attempt-budget check would reject anyway; this
    is the same rule enforced proactively here rather than only reactively
    at requeue time — see the H3-6-B design's "exhausted attempts" section).

    H3-7-B, critical invariant: this function NEVER calls
    `WhatsAppClient.send_text_message()` — not here, not on a persistence
    retry, not when every persistence attempt is exhausted. If every
    `mark_sent` attempt exhausts (Meta already confirmed acceptance, but
    the database write never durably completed after
    `whatsapp_outbound_outcome_persist_max_attempts` tries), the row is
    deliberately left exactly as it is (`SENDING`) — no `FAILED`
    transition, no retry schedule, no fabricated `ConversationMessage`, no
    new outbound-send row, no second Meta call. H3-6-C's existing
    stale-SENDING sweep is the ONLY thing that will ever resolve it, to the
    same conservative `UNKNOWN` any other unresolvable `SENDING` row gets —
    not a new state, not a new column, exactly per the H3-7 design's
    explicit rejection of inventing delivery certainty the system does not
    durably have.

    H3-6-E: `outbound_sent`/`outbound_failed`/`outbound_unknown` are only
    ever logged once the worker KNOWS the write actually succeeded or was
    already durably established (never merely because Meta returned a
    2xx) — see each branch below. A `mark_*` call returning `None` on a
    clean (non-exhausted) attempt is a genuine race with something else
    that already changed the row (e.g. a concurrent stale-recovery) — see
    `_log_persistence_race` — never reported as a success.
    """
    max_persist_attempts = get_settings().whatsapp_outbound_outcome_persist_max_attempts

    if wa_message_id is not None:
        result = await _persist_and_publish(
            lambda repo: repo.mark_sent(outbound_send_id, wa_message_id=wa_message_id),
            max_attempts=max_persist_attempts,
        )
        if result.exhausted:
            # H3-7-B §16 — MUST NOT call Meta again, MUST NOT mark FAILED,
            # MUST NOT schedule a retry, MUST NOT fabricate SENT/UNKNOWN.
            # High-signal log only; the row stays SENDING for H3-6-C to
            # eventually, conservatively resolve. Never logs the wamid
            # itself — only that one was received.
            logger.error(
                "whatsapp_outbound_worker.outbound_sent_persistence_exhausted",
                extra={
                    "outbound_send_id": str(outbound_send_id),
                    "meta_wamid_received": True,
                    "persistence_attempts": max_persist_attempts,
                    "attempt_count": attempt_count,
                },
            )
            return
        if result.row is not None:
            logger.info(
                "whatsapp_outbound_worker.outbound_sent",
                extra={
                    "outbound_send_id": str(outbound_send_id),
                    "status": result.row.status.value,
                    "attempt_count": attempt_count,
                },
            )
            return
        # H3-7-B §13 — a clean `None`: the FIRST attempt may genuinely have
        # committed but had its own success response lost to the exact
        # same class of transient connection failure (a dropped connection
        # right after COMMIT, before the client read the result) — a
        # RETRY attempt's `mark_sent` would then correctly find the row no
        # longer `SENDING` and return `None`, indistinguishable at the SQL
        # level from a genuine race. Check explicitly before concluding
        # it's a race: if the row is already SENT with THIS SAME wamid,
        # treat it as the already-completed persistence it is — never
        # revert it, never create a second `ConversationMessage`, never
        # call Meta again.
        existing = await _get_outbound_send(outbound_send_id)
        if (
            existing is not None
            and existing.status == OutboundSendStatus.SENT
            and existing.wa_message_id == wa_message_id
        ):
            await _publish_state(existing)
            logger.info(
                "whatsapp_outbound_worker.outbound_sent",
                extra={
                    "outbound_send_id": str(outbound_send_id),
                    "status": existing.status.value,
                    "attempt_count": attempt_count,
                    "idempotent_retry": True,
                },
            )
            return
        _log_persistence_race(outbound_send_id=outbound_send_id, outcome="SENT", attempt_count=attempt_count)
        return

    assert failure is not None
    if failure.category is None:
        result = await _persist_and_publish(
            lambda repo: repo.mark_unknown(outbound_send_id, reason=failure.message),
            max_attempts=max_persist_attempts,
        )
        if result.exhausted:
            logger.error(
                "whatsapp_outbound_worker.outbound_outcome_persistence_exhausted",
                extra={
                    "outbound_send_id": str(outbound_send_id),
                    "outcome": "UNKNOWN",
                    "persistence_attempts": max_persist_attempts,
                    "attempt_count": attempt_count,
                },
            )
            return
        if result.row is not None:
            logger.info(
                "whatsapp_outbound_worker.outbound_unknown",
                extra={
                    "outbound_send_id": str(outbound_send_id),
                    "status": result.row.status.value,
                    "attempt_count": attempt_count,
                },
            )
            return
        _log_persistence_race(outbound_send_id=outbound_send_id, outcome="UNKNOWN", attempt_count=attempt_count)
        return

    next_retry_at = None
    max_attempts = get_settings().whatsapp_outbound_max_attempts
    retryable = failure.category in RETRYABLE_SEND_FAILURE_CATEGORIES and attempt_count < max_attempts
    if retryable:
        delay = capped_exponential_backoff_seconds(attempt_count)
        next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=delay)

    result = await _persist_and_publish(
        lambda repo: repo.mark_failed(
            outbound_send_id, category=failure.category, error=failure.message, next_retry_at=next_retry_at
        ),
        max_attempts=max_persist_attempts,
    )
    if result.exhausted:
        logger.error(
            "whatsapp_outbound_worker.outbound_outcome_persistence_exhausted",
            extra={
                "outbound_send_id": str(outbound_send_id),
                "outcome": "FAILED",
                "persistence_attempts": max_persist_attempts,
                "attempt_count": attempt_count,
            },
        )
        return
    if result.row is not None:
        logger.info(
            "whatsapp_outbound_worker.outbound_failed",
            extra={
                "outbound_send_id": str(outbound_send_id),
                "status": result.row.status.value,
                "failure_category": failure.category.value,
                "attempt_count": attempt_count,
                "max_attempts": max_attempts,
                "retryable": retryable,
                "next_retry_at": next_retry_at.isoformat() if next_retry_at else None,
            },
        )
        return
    _log_persistence_race(outbound_send_id=outbound_send_id, outcome="FAILED", attempt_count=attempt_count)


async def _process_one(outbound_send_id: uuid.UUID) -> bool:
    """Claim -> (resolve send target) -> call Meta -> record outcome, with
    the Meta call itself made with NO database transaction held open (see
    module docstring). Never raises — every path records a taxonomy
    outcome, INCLUDING the "couldn't resolve conversation/account" case
    (H3-6-C — see below): that used to leave the row `SENDING` forever
    (H3-6-A's own audit finding), which is no longer correct now that
    H3-6-B's retry machinery exists to actually act on a `NOT_SENT`
    classification.

    H3-6-E: returns whether this candidate was actually claimed (and thus
    processed THIS pass) — purely for `run_once`'s pass-level summary;
    existing callers that ignore the return value are unaffected.
    """
    claimed = await _claim(outbound_send_id)
    if claimed is None:
        # Another worker/process already claimed it, or it's no longer
        # QUEUED for some other reason — expected, not an error.
        return False
    await _publish_state(claimed)

    target = await _load_send_target(claimed.conversation_id)
    if target is None:
        # H3-6-C: `_load_send_target` is a plain DB read with no Meta
        # interaction anywhere in it — every one of its `None`-returning
        # branches (conversation missing, account missing, account
        # disconnected) happens strictly before any Meta call could ever
        # occur. That is POSITIVE evidence Meta was never reached, exactly
        # the same standing `ConnectTimeout`/`PoolTimeout` already has —
        # so this reuses the identical `NOT_SENT` failure machinery
        # (`_record_outcome`, unchanged) rather than leaving the row
        # `SENDING` or inventing a second classification path. The next
        # H3-6-B retry-sweep pass re-checks the account fresh; if it's
        # reconnected by then, the retry can succeed, if not, the existing
        # max-attempt policy governs exactly as for any other retryable
        # failure — see the H3-6-C design's account-disconnect-race
        # section for why this is deliberately NOT `UNKNOWN`.
        logger.warning(
            "whatsapp_outbound_worker.outbound_send_target_unresolved",
            extra={
                "outbound_send_id": str(claimed.id),
                "conversation_id": str(claimed.conversation_id),
                "attempt_count": claimed.attempt_count,
                "failure_category": SendFailureCategory.NOT_SENT.value,
            },
        )
        await _record_outcome(
            claimed.id,
            wa_message_id=None,
            failure=_ClassifiedFailure(
                SendFailureCategory.NOT_SENT,
                "send target unresolved (conversation/account/phone number missing or account disconnected) "
                "— no Meta call was made",
            ),
            attempt_count=claimed.attempt_count,
        )
        return True
    access_token, phone_number_id, to = target

    try:
        response = await whatsapp_client.send_text_message(
            access_token=access_token, phone_number_id=phone_number_id, to=to, body=claimed.text_body
        )
    except (WhatsAppCredentialsInvalidError, ExternalServiceException) as exc:
        failure = _classify_send_failure(exc)
        logger.warning(
            "whatsapp_outbound_worker.send_failed",
            extra={
                "outbound_send_id": str(claimed.id),
                "category": failure.category.value if failure.category else "AMBIGUOUS",
                "error": failure.message,
            },
        )
        await _record_outcome(
            claimed.id, wa_message_id=None, failure=failure, attempt_count=claimed.attempt_count
        )
        await _request_account_check(phone_number_id, exc)
        return True

    wa_message_id = _extract_wa_message_id(response)
    if wa_message_id is None:
        # 2xx received but no usable wamid — AMBIGUOUS, never SENT.
        logger.warning(
            "whatsapp_outbound_worker.accepted_without_wamid",
            extra={"outbound_send_id": str(claimed.id)},
        )
        await _record_outcome(
            claimed.id,
            wa_message_id=None,
            failure=_ClassifiedFailure(None, "2xx response without a valid wamid"),
            attempt_count=claimed.attempt_count,
        )
        return True

    logger.info(
        "whatsapp_outbound_worker.sent",
        extra={"outbound_send_id": str(claimed.id), "wa_message_ref": message_ref(wa_message_id)},
    )
    await _record_outcome(claimed.id, wa_message_id=wa_message_id, failure=None, attempt_count=claimed.attempt_count)
    # H3-4, fast path: reconstruct in the SAME pass, right after the outcome
    # that made it possible is durably committed. See module docstring for
    # the second, crash-recovery path (`run_once`'s own
    # `list_sent_pending_reconstruction` sweep, below) that covers a crash
    # between the line above and this one.
    await _reconstruct_one(claimed.id)
    return True


async def _recover_one(outbound_send_id: uuid.UUID, *, stale_before: datetime) -> bool:
    """H3-6-C: the stale-`SENDING` recovery, in its own short,
    immediately-committed transaction — same "atomic transition, then get
    out" shape as `_claim`/`_requeue_one`. A `None` result from
    `recover_stale_sending` (row no longer eligible — already recovered by
    a concurrent pass, or resolved to a real outcome in the meantime) is
    expected, not an error.

    H3-6-E: returns whether a recovery actually occurred, purely for
    `run_once`'s pass-level summary.
    """
    async with database.session_scope() as session:
        recovered = await WhatsAppOutboundSendRepository(session).recover_stale_sending(
            outbound_send_id, stale_before=stale_before
        )
    if recovered is None:
        return False
    await _publish_state(recovered)
    logger.info(
        "whatsapp_outbound_worker.outbound_stale_sending_recovered",
        extra={
            "outbound_send_id": str(outbound_send_id),
            "attempt_count": recovered.attempt_count,
            "claimed_at": recovered.claimed_at.isoformat() if recovered.claimed_at else None,
            "stale_before": stale_before.isoformat(),
            "reason": recovered.last_error,
        },
    )
    return True


async def _requeue_one(outbound_send_id: uuid.UUID, *, max_attempts: int) -> bool:
    """H3-6-B: the retry-requeue, in its own short, immediately-committed
    transaction — same "atomic transition, then get out" shape as `_claim`.
    A `None` result from `requeue_failed` (row no longer eligible — already
    requeued by a concurrent pass, attempt budget changed, no longer due,
    etc.) is expected, not an error; nothing further happens for it this
    pass, since the normal `QUEUED` sweep below will pick it up once it
    genuinely is `QUEUED`.

    H3-6-E: returns whether a requeue actually occurred, purely for
    `run_once`'s pass-level summary.
    """
    async with database.session_scope() as session:
        requeued = await WhatsAppOutboundSendRepository(session).requeue_failed(
            outbound_send_id, max_attempts=max_attempts
        )
    if requeued is None:
        return False
    await _publish_state(requeued)
    logger.info(
        "whatsapp_outbound_worker.outbound_retry_requeued",
        extra={
            "outbound_send_id": str(outbound_send_id),
            "attempt_count": requeued.attempt_count,
            "max_attempts": max_attempts,
            "failure_category": (
                parse_failure_category(requeued.last_error).value
                if parse_failure_category(requeued.last_error)
                else None
            ),
            "next_retry_at": requeued.next_retry_at.isoformat() if requeued.next_retry_at else None,
        },
    )
    return True


async def run_once(*, settings: Settings | None = None) -> int:
    """Process, in order: one batch of stale `SENDING` rows (H3-6-C's
    recovery sweep — transitions each straight to `UNKNOWN`, never calling
    Meta), THEN one batch of due, retryable `FAILED` rows (H3-6-B's retry
    sweep — requeues each straight back to `QUEUED`, never calling Meta
    itself), THEN one batch of `QUEUED` rows, THEN one batch of `SENT` rows
    still missing their `conversation_messages` reconstruction (H3-4's
    crash-recovery sweep — see module docstring). Returns how many
    candidates were attempted across all four, not how many succeeded —
    split out from `run_forever` so tests can drive exactly one pass
    deterministically, same reasoning as every other worker's own
    `run_once` in this codebase.

    Stale-recovery runs first (rather than, say, last) purely because it's
    the most conservative sweep — recovering an abandoned claim to
    `UNKNOWN` can never interact with or be raced by any of the other three
    sweeps in a way that matters; ordering it first just means a row that
    genuinely IS abandoned stops being a candidate for anything else as
    early as possible in the pass. The retry sweep still runs before the
    `QUEUED` sweep so a row it requeues in THIS pass is immediately
    eligible for that sweep in the same pass — not a correctness
    requirement (the next pass would pick it up regardless), just avoids an
    unnecessary extra poll-interval's delay.

    H3-6-E: logs one pass-level `run_once_summary` event with per-sweep
    candidate/acted-on counts — but ONLY when at least one candidate existed
    across all four sweeps, so an idle poll (the common case) produces zero
    log lines, not noise. Every count here comes for free from the loops
    already running (`len()` of a list already fetched, or a running tally
    of each helper's own boolean return) — no extra `COUNT(*)` query is
    issued merely for this log line.

    H3-7-A: the stale-recovery, retry-requeue, and QUEUED-processing loops
    each wrap their per-item call in `_safe_item` — an unexpected exception
    on one candidate is logged and treated as "nothing happened for this
    item this pass" (`False`), never aborting the rest of that loop's
    candidates or escaping to crash `run_forever()`. The reconstruction
    loop is deliberately NOT wrapped again here — `_reconstruct_one` has
    had its own internal `try/except` since H3-4.
    """
    settings = settings or get_settings()

    stale_before = datetime.now(timezone.utc) - timedelta(
        seconds=settings.whatsapp_outbound_sending_stale_timeout_seconds
    )
    async with database.session_scope() as session:
        stale_sending_ids = [
            row.id
            for row in await WhatsAppOutboundSendRepository(session).list_stale_sending(
                stale_before=stale_before, limit=settings.whatsapp_outbound_batch_size
            )
        ]
    stale_sending_recovered = sum(
        [
            await _safe_item(
                _recover_one(outbound_send_id, stale_before=stale_before),
                operation="stale_recovery",
                outbound_send_id=outbound_send_id,
            )
            for outbound_send_id in stale_sending_ids
        ]
    )

    async with database.session_scope() as session:
        retry_due_ids = [
            row.id
            for row in await WhatsAppOutboundSendRepository(session).list_retry_due(
                max_attempts=settings.whatsapp_outbound_max_attempts, limit=settings.whatsapp_outbound_batch_size
            )
        ]
    retry_requeued = sum(
        [
            await _safe_item(
                _requeue_one(outbound_send_id, max_attempts=settings.whatsapp_outbound_max_attempts),
                operation="retry_requeue",
                outbound_send_id=outbound_send_id,
            )
            for outbound_send_id in retry_due_ids
        ]
    )

    # Sendlo V1.1 §5.7: never send for an owner with an open account-
    # deletion request; when restriction state is UNKNOWN, send nothing this
    # pass (fail closed — rows stay QUEUED).
    restricted = await restriction_gate.restricted_set()
    if restricted is None:
        logger.warning("whatsapp_outbound_worker.deferred_restriction_unknown")
        queued_ids = []
    else:
        async with database.session_scope() as session:
            queued_ids = [
                row.id for row in await WhatsAppOutboundSendRepository(session).list_queued(
                    limit=settings.whatsapp_outbound_batch_size, exclude_user_ids=restricted
                )
            ]
    queued_processed = sum(
        [
            await _safe_item(_process_one(outbound_send_id), operation="process_queued", outbound_send_id=outbound_send_id)
            for outbound_send_id in until_shutdown(queued_ids)
        ]
    )

    async with database.session_scope() as session:
        pending_reconstruction_ids = [
            row.id
            for row in await WhatsAppOutboundSendRepository(session).list_sent_pending_reconstruction(
                limit=settings.whatsapp_outbound_batch_size
            )
        ]
    sent_reconstructed = sum(
        [await _reconstruct_one(outbound_send_id) for outbound_send_id in pending_reconstruction_ids]
    )

    total = len(stale_sending_ids) + len(retry_due_ids) + len(queued_ids) + len(pending_reconstruction_ids)
    if total > 0:
        logger.info(
            "whatsapp_outbound_worker.run_once_summary",
            extra={
                "stale_sending_candidates": len(stale_sending_ids),
                "stale_sending_recovered": stale_sending_recovered,
                "retry_due_candidates": len(retry_due_ids),
                "retry_requeued": retry_requeued,
                "queued_candidates": len(queued_ids),
                "queued_processed": queued_processed,
                "sent_reconstruction_candidates": len(pending_reconstruction_ids),
                "sent_reconstructed": sent_reconstructed,
            },
        )

    return total


async def _check_accounts_forever(settings: Settings) -> None:
    """Runs beside the sending loop because this process already is the one that calls Meta and is covered by the
    account-restriction checks. Only waits on the network, so it never holds up a reply."""
    while True:
        try:
            await check_due_accounts(database, whatsapp_client, settings, restriction_gate)
        except Exception as exc:  # noqa: BLE001 - database away: try again next time
            logger.warning(
                "whatsapp_outbound_worker.account_checks_failed", extra={"exception_type": type(exc).__name__}
            )
        await asyncio.sleep(_ACCOUNT_CHECK_POLL_SECONDS)


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.whatsapp-outbound-worker", settings.log_level, protect_credentials=True)

    heartbeat_task = asyncio.create_task(
        run_heartbeat(is_healthy=reporting_health(OUTBOUND_WORKER, _is_healthy, redis_client))
    )
    account_check_task = asyncio.create_task(_check_accounts_forever(settings))
    logger.info(
        "whatsapp_outbound_worker.started",
        extra={
            "poll_interval": settings.whatsapp_outbound_poll_interval_seconds,
            "account_checks": whatsapp_client.meta_app_id is not None,
        },
    )

    try:
        while not shutdown_requested():
            _mark_progress()
            processed = await run_once(settings=settings)
            if processed == 0:
                await shutdown_sleep(settings.whatsapp_outbound_poll_interval_seconds)
    finally:
        for task in (heartbeat_task, account_check_task):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await whatsapp_client.close()
        await redis_client.close()
        await database.dispose()


if __name__ == "__main__":
    run_worker(run_forever)
