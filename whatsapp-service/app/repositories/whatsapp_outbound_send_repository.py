"""Persistence for `WhatsAppOutboundSend` (H3-2 — repository/state-machine
foundation; extended in H3-3 with `list_queued`, the worker's polling read;
extended in H3-4 with `list_sent_pending_reconstruction`/
`link_conversation_message`, the two reads/writes
`ConversationService.reconstruct_outbound_message` needs; extended in
H3-6-B with `list_retry_due`/`requeue_failed`, the bounded automatic-retry
requeue for the two retryable `FAILED` categories; extended in H3-6-P0 with
`delete_for_user`, the deletion-saga step; extended in H3-6-C with
`list_stale_sending`/`recover_stale_sending`, the abandoned-claim recovery
described below). No Meta calls happen in this file — that's
`app/workers/whatsapp_outbound_worker.py` (H3-3). No realtime publishing and
no `conversation_messages` row creation happen here either — those live in
`ConversationService` (`app/services/conversation_service.py`), which is
where H4 reconciliation already lives too; this repository only tracks the
outbound-send row's own state and its link to the eventual message.
`send_reply` does not call anything in this file; this repository (and the
H3-3 worker that uses it) exist, correctly, disconnected from the existing
send path.

State machine (see the approved H3 design doc for the full reasoning):

    QUEUED --claim()--> SENDING
    SENDING --mark_sent()-->    SENT     (terminal)
    SENDING --mark_failed()-->  FAILED   (terminal for CONFIRMED_REJECTED_TERMINAL;
                                          for NOT_SENT/CONFIRMED_REJECTED_RETRYABLE,
                                          see requeue_failed() below)
    SENDING --mark_unknown()--> UNKNOWN  (terminal, NEVER auto-retried)
    SENDING --recover_stale_sending()--> UNKNOWN (H3-6-C — an abandoned claim,
                                          `claimed_at` older than the configured
                                          timeout; NEVER back to QUEUED — see
                                          that method's own docstring for why)
    FAILED  --requeue_failed()--> QUEUED (H3-6-B — retryable + due + attempt
                                           budget not exhausted ONLY)

Every transition method (`claim`, `mark_sent`, `mark_failed`, `mark_unknown`,
`requeue_failed`) is a single atomic `UPDATE ... WHERE id = :id AND status =
<required current status>` (plus, for `requeue_failed`, the additional
attempt-budget/due-time/category predicates — see its own docstring),
mirroring `gmb-service`'s `GmbPostScheduleRepository.claim` exactly — the
WHERE clause on the CURRENT status is what makes an invalid transition
structurally impossible rather than merely application-checked: two
concurrent callers racing the same row can never both succeed, and a caller
attempting e.g. `mark_sent` on a row that is already SENT, FAILED, UNKNOWN,
or still QUEUED simply matches zero rows and gets `None` back — there is no
window in which an if/else check could be raced.

`mark_failed` itself still does NOT transition back to QUEUED — it only
*records* the outcome, including whether it is the retryable kind (via the
category encoded in `last_error`) and an optional `next_retry_at`. As of
H3-6-B, `requeue_failed` (below) is the dedicated, separate primitive that
actually performs the `FAILED -> QUEUED` transition, called only by the
outbound worker's retry sweep (`app/workers/whatsapp_outbound_worker.py`)
for a row that is due, retryable, and not yet attempt-exhausted — never by
`mark_failed` itself, keeping "record an outcome" and "decide to retry it"
as two distinct, separately-testable operations.

`mark_failed` refuses `SendFailureCategory` values that don't exist (there
are only two, both retryable-adjacent) and, more importantly, there is no
way to call it with an AMBIGUOUS outcome at all — `mark_unknown` is the only
method that can produce `UNKNOWN`, and it takes no category, only a free-text
reason. This is the concrete enforcement of the design doc's rule that an
ambiguous outcome must never be recorded as a retryable (or any) FAILED row.
"""

import uuid
from datetime import datetime

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import RETRYABLE_SEND_FAILURE_CATEGORIES, OutboundSendStatus, SendFailureCategory
from app.models.whatsapp_outbound_send import WhatsAppOutboundSend

# The delimiter between the encoded category and the human-readable message
# in `last_error` — see module docstring and `parse_failure_category` below
# for why this exists instead of a dedicated column.
_CATEGORY_DELIMITER = ": "


def _encode_last_error(category: SendFailureCategory, error: str) -> str:
    return f"{category.value}{_CATEGORY_DELIMITER}{error}"


def parse_failure_category(last_error: str | None) -> SendFailureCategory | None:
    """Decodes the category `mark_failed` encoded into `last_error`. Returns
    `None` for a `mark_unknown` row (never category-prefixed — an ambiguous
    outcome has no `SendFailureCategory` by definition) or a row with no
    `last_error` at all (e.g. still QUEUED/SENDING/SENT). Never raises on an
    unrecognized prefix — treated the same as "no category", since a
    genuinely malformed value here must never crash whatever later reads it
    (e.g. a future worker deciding retryability).
    """
    if not last_error:
        return None
    prefix, _, _ = last_error.partition(_CATEGORY_DELIMITER)
    try:
        return SendFailureCategory(prefix)
    except ValueError:
        return None


def is_retryable_category(category: SendFailureCategory | None) -> bool:
    """The ONLY place retryability is decided — explicit, from the stored
    category, never inferred from `attempt_count`/age/status alone (see
    module docstring and the design doc's governing principle)."""
    return category in RETRYABLE_SEND_FAILURE_CATEGORIES


# H3-6-B — the exact `last_error` prefixes a retryable category is always
# encoded with (`_encode_last_error`, above), reused here so `list_retry_due`/
# `requeue_failed` can filter on retryability entirely inside a single SQL
# `WHERE` clause (a `LIKE 'PREFIX%'` per retryable category) instead of a
# separate application-side `parse_failure_category` read-then-decide step —
# see both methods' own docstrings for why that matters for atomicity.
_RETRYABLE_LAST_ERROR_PREFIXES: tuple[str, ...] = tuple(
    _encode_last_error(category, "") for category in RETRYABLE_SEND_FAILURE_CATEGORIES
)

# H3-6-C — the fixed, grep-able `last_error` text a stale-SENDING recovery
# records (`recover_stale_sending`, below). Deliberately NOT
# category-prefixed the way `mark_failed`'s encoding is (see
# `mark_unknown`'s own docstring for why an ambiguous/`UNKNOWN` outcome
# never gets a `SendFailureCategory` prefix) — a fixed string is still
# "machine-readable" per the H3-6-C design without a new DB column, since
# every stale recovery writes the exact same text.
STALE_SENDING_RECOVERY_REASON = "stale SENDING claim recovered after configured timeout"


def classify_unknown_reason(last_error: str | None) -> str | None:
    """H3-6-D — best-effort, read-only classification of an `UNKNOWN` row's
    free-text `last_error` into one of a handful of coarse, human-named
    categories, purely to make investigation output more scannable.

    NEVER authoritative — unlike `parse_failure_category` (which decodes a
    stable, deliberate `SendFailureCategory` prefix `mark_failed` itself
    writes), `UNKNOWN` rows' `last_error` is plain free text assembled by
    `_classify_send_failure`'s AMBIGUOUS branches, `_process_one`'s
    "no wamid" branch, and `recover_stale_sending`'s fixed reason string —
    none of it is a versioned, guaranteed-stable encoding. This function
    only recognizes the EXACT message shapes the current code actually
    produces; the caller must always return the raw `last_error` alongside
    this derived hint, never in place of it, so a misclassification (or a
    future code change to the message wording) never loses information —
    it only makes this particular hint stale, which is exactly why the
    hint is never claimed to be more than a hint. Returns `None` (never a
    guess) for empty/missing input or anything unrecognized.
    """
    if not last_error:
        return None
    if last_error == STALE_SENDING_RECOVERY_REASON:
        return "STALE_SENDING_RECOVERY"
    if last_error == "2xx response without a valid wamid":
        return "ACCEPTED_WITHOUT_WAMID"
    if "WriteTimeout" in last_error:
        return "WRITE_TIMEOUT"
    if "ReadTimeout" in last_error:
        return "READ_TIMEOUT"
    if last_error.startswith("HTTP 5") and "ambiguous" in last_error:
        # Only 5xx ever reaches `mark_unknown` this way — 429 and other 4xx
        # are always `mark_failed`'d instead (see `_classify_send_failure`),
        # so this can't collide with a retryable/terminal FAILED category.
        return "HTTP_5XX"
    if "ambiguous" in last_error:
        # Any other transport-level AMBIGUOUS case (a dropped connection,
        # an unrecognized exception type) — deliberately the same catch-all
        # `_classify_send_failure`'s own module docstring describes them as.
        return "TRANSPORT_AMBIGUOUS"
    return None


class WhatsAppOutboundSendRepository:
    """CRUD + state-machine access to the `whatsapp.whatsapp_outbound_sends` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self, *, conversation_id: uuid.UUID, user_id: uuid.UUID, idempotency_key: str, text_body: str
    ) -> WhatsAppOutboundSend:
        """Insert a new `QUEUED` row. Does not call Meta.

        Deliberately does NOT catch `IntegrityError` on a duplicate
        `(user_id, idempotency_key)` the way e.g.
        `ConversationMessageRepository.create_if_not_duplicate` swallows a
        duplicate `wa_message_id` — outbound idempotency needs the caller
        (a future API layer, not built in this phase) to inspect the
        *existing* row's status and branch accordingly (already-`SENT`?
        return it; still `SENDING`? reject as in-progress; `UNKNOWN`? reject
        as ambiguous), not just silently get nothing back. Callers that want
        that existing row should catch the `IntegrityError` and call
        `get_by_idempotency_key`.

        Still wrapped in a SAVEPOINT (same reasoning as every other
        `begin_nested()` use in this codebase): a caller composing this
        insert with other work in a larger transaction must not have that
        other, already-flushed work rolled back just because this one
        insert collided.
        """
        send = WhatsAppOutboundSend(
            conversation_id=conversation_id,
            user_id=user_id,
            idempotency_key=idempotency_key,
            text_body=text_body,
        )
        async with self._session.begin_nested():
            self._session.add(send)
            await self._session.flush()
        return send

    async def get_by_id(self, outbound_send_id: uuid.UUID) -> WhatsAppOutboundSend | None:
        # `populate_existing=True` matters here specifically because every
        # `claim`/`mark_*` method re-fetches via this method immediately
        # after issuing a raw `UPDATE ... RETURNING` (with
        # `synchronize_session=False`, deliberately not synchronized into
        # the ORM session). Without it, `session.get()` would short-circuit
        # to the identity map and hand back the SAME Python object a
        # caller's earlier `create()`/`claim()` call already loaded —
        # silently stale, still showing the pre-update `status`. This
        # forces a fresh read and overwrites that cached object's
        # attributes with what was just committed... in the same
        # transaction (not yet durably committed to other transactions,
        # exactly as intended — see module docstring on transaction
        # boundaries).
        return await self._session.get(WhatsAppOutboundSend, outbound_send_id, populate_existing=True)

    async def get_by_idempotency_key(
        self, *, user_id: uuid.UUID, idempotency_key: str
    ) -> WhatsAppOutboundSend | None:
        """The durable authority for logical-send identity (see module
        docstring) — lets a caller distinguish "no existing request" (`None`)
        from any of the five persisted states on the returned row's
        `status`.
        """
        stmt = select(WhatsAppOutboundSend).where(
            WhatsAppOutboundSend.user_id == user_id,
            WhatsAppOutboundSend.idempotency_key == idempotency_key,
        )
        return await self._session.scalar(stmt)

    async def get_unknown_for_investigation(self, outbound_send_id: uuid.UUID) -> WhatsAppOutboundSend | None:
        """H3-6-D — read-only operator/admin investigation lookup. Returns
        the row ONLY if it is currently `UNKNOWN`; `None` otherwise —
        including both "doesn't exist at all" and "exists but isn't
        `UNKNOWN`", deliberately indistinguishable from each other (same
        "can't tell missing from not-eligible" posture used throughout this
        codebase, e.g. `ConversationService`'s own ownership checks) —
        `UNKNOWN` is the only status this tooling exists to investigate;
        see the H3-6-D design for why a broader "any status" lookup is
        explicitly out of scope for this phase.

        A plain `SELECT` — no row lock (`with_for_update` is never used
        here), and deliberately NOT `populate_existing=True` the way
        `get_by_id` needs for its own reason (recovering from a raw
        `UPDATE ... RETURNING` in the SAME transaction, which this method
        never follows). Cannot mutate `status`, `attempt_count`,
        `next_retry_at`, `last_error`, or `updated_at` — nothing here is a
        write statement at all.
        """
        stmt = select(WhatsAppOutboundSend).where(
            WhatsAppOutboundSend.id == outbound_send_id,
            WhatsAppOutboundSend.status == OutboundSendStatus.UNKNOWN,
        )
        return await self._session.scalar(stmt)

    async def get_for_user_and_conversation(
        self, outbound_send_id: uuid.UUID, *, user_id: uuid.UUID, conversation_id: uuid.UUID
    ) -> WhatsAppOutboundSend | None:
        """H3-6-E — customer-facing status lookup: returns the row ONLY if
        it belongs to BOTH the given `user_id` AND the given
        `conversation_id` — both ownership predicates are inside this one
        `SELECT`'s `WHERE` clause (never a bare `get_by_id` followed by an
        application-side ownership check), so a caller can never retrieve
        another user's row, nor retrieve a row that genuinely is theirs but
        under a `conversation_id` other than the one named in the URL. Any
        status is returned here (unlike `get_unknown_for_investigation`,
        which is deliberately narrowed to `UNKNOWN`) — this is the
        all-states customer status read, authorized by ownership rather
        than scoped by status.

        A plain `SELECT` — no row lock, no mutation. Returns `None`
        uniformly for "doesn't exist", "exists but belongs to another
        user", and "exists and is the caller's but under a different
        conversation" — deliberately indistinguishable, same posture as
        every other ownership-checked lookup in this codebase (e.g.
        `ConversationService.list_messages`), so a caller can never
        enumerate another user's outbound-send ids by observing a
        different error for each case.
        """
        stmt = select(WhatsAppOutboundSend).where(
            WhatsAppOutboundSend.id == outbound_send_id,
            WhatsAppOutboundSend.user_id == user_id,
            WhatsAppOutboundSend.conversation_id == conversation_id,
        )
        return await self._session.scalar(stmt)

    async def list_queued(
        self, *, limit: int = 100, exclude_user_ids: set[str] | None = None
    ) -> list[WhatsAppOutboundSend]:
        """H3-3 — the worker's polling query: candidate rows to attempt
        `claim()` on, oldest first. Deliberately `status = QUEUED` only —
        never `FAILED` (even a retryable one) or `UNKNOWN`, regardless of
        `next_retry_at`: automatic retry/recovery of those is explicitly
        out of scope until a later phase builds it (see module docstring
        and the design doc). Same shape as `Event.list_due`/
        `MessageDelivery.list_due`, minus the `next_retry_at` filter those
        use — nothing in this phase ever sets `next_retry_at` on a `QUEUED`
        row, so there's nothing to filter on yet.

        This is a plain read — it does not claim anything. Two workers
        calling this concurrently may (and are expected to) see the same
        candidates; `claim()` is what decides who actually gets each one.

        Sendlo V1.1 §5.7: `exclude_user_ids` (owners with an open account-
        deletion request) are filtered IN the query — their rows stay
        QUEUED, untouched, and never take batch slots.
        """
        stmt = (
            select(WhatsAppOutboundSend)
            .where(WhatsAppOutboundSend.status == OutboundSendStatus.QUEUED)
            .where(
                WhatsAppOutboundSend.user_id.not_in([uuid.UUID(u) for u in exclude_user_ids])
                if exclude_user_ids else True
            )
            .order_by(WhatsAppOutboundSend.created_at)
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def list_retry_due(self, *, max_attempts: int, limit: int = 100) -> list[WhatsAppOutboundSend]:
        """H3-6-B — the worker's retry-sweep polling query: `FAILED` rows
        that are (a) in a retryable category (`NOT_SENT`/
        `CONFIRMED_REJECTED_RETRYABLE`, decided by the same `last_error`
        prefix `mark_failed` encoded — never `CONFIRMED_REJECTED_TERMINAL`,
        which is never given a `next_retry_at` in the first place), (b) due
        (`next_retry_at <= now`), and (c) not yet attempt-exhausted
        (`attempt_count < max_attempts`). Most-overdue first.

        Purely a read, same "list vs. atomically transition" split as
        `list_queued`/`claim` — `requeue_failed` (below) is what actually
        decides which candidate wins if two sweeps overlap; this method
        itself claims nothing and is safe to call concurrently.
        """
        stmt = (
            select(WhatsAppOutboundSend)
            .where(
                WhatsAppOutboundSend.status == OutboundSendStatus.FAILED,
                WhatsAppOutboundSend.attempt_count < max_attempts,
                WhatsAppOutboundSend.next_retry_at.is_not(None),
                WhatsAppOutboundSend.next_retry_at <= func.now(),
                or_(*(WhatsAppOutboundSend.last_error.startswith(p) for p in _RETRYABLE_LAST_ERROR_PREFIXES)),
            )
            .order_by(WhatsAppOutboundSend.next_retry_at)
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def list_sent_pending_reconstruction(self, *, limit: int = 100) -> list[WhatsAppOutboundSend]:
        """H3-4 — the worker's second polling query, run every pass alongside
        `list_queued`: `SENT` rows whose `conversation_messages` row was
        never (or not yet) created — the durable trace of Case 2 in the H3-4
        design (a crash between `mark_sent`'s commit and
        `reconstruct_outbound_message` running). This is what makes
        reconstruction eventually happen even if the worker died in that
        exact window; the immediate, same-pass reconstruction attempt right
        after `mark_sent` (in `app/workers/whatsapp_outbound_worker.py`) is
        just the fast path, not the only path.

        Never calls Meta, never touches `status` — purely a read used to
        find work for `ConversationService.reconstruct_outbound_message`,
        which does the actual (idempotent) reconstruction.
        """
        stmt = (
            select(WhatsAppOutboundSend)
            .where(
                WhatsAppOutboundSend.status == OutboundSendStatus.SENT,
                WhatsAppOutboundSend.conversation_message_id.is_(None),
            )
            .order_by(WhatsAppOutboundSend.created_at)
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def link_conversation_message(
        self, outbound_send_id: uuid.UUID, *, conversation_message_id: uuid.UUID
    ) -> WhatsAppOutboundSend | None:
        """H3-4 — records which `ConversationMessage` this (already `SENT`)
        row's `wa_message_id` was reconstructed into. Not a state transition
        (`status` stays `SENT`) — same atomic-WHERE-clause idiom as the
        transition methods above anyway, so that a losing concurrent
        reconstruction attempt's own call here (after it found, rather than
        created, the message — see `ConversationService
        .reconstruct_outbound_message`) is a harmless no-op instead of a
        competing overwrite: `WHERE conversation_message_id IS NULL` means
        only the first caller to reach this ever actually sets it.
        """
        stmt = (
            update(WhatsAppOutboundSend)
            .where(
                WhatsAppOutboundSend.id == outbound_send_id,
                WhatsAppOutboundSend.conversation_message_id.is_(None),
            )
            .values(conversation_message_id=conversation_message_id, updated_at=func.now())
            .returning(WhatsAppOutboundSend.id)
            .execution_options(synchronize_session=False)
        )
        if (await self._session.execute(stmt)).first() is None:
            return None
        return await self.get_by_id(outbound_send_id)

    async def claim(self, outbound_send_id: uuid.UUID) -> WhatsAppOutboundSend | None:
        """Atomic `QUEUED -> SENDING`. Returns the claimed row, or `None` if
        it was not `QUEUED` (already claimed by another worker/call, or in
        any terminal state) — never raises for that case, since "someone
        else already has it" is an expected, not exceptional, outcome for a
        concurrent claim attempt. See module docstring for why the WHERE
        clause alone is the entire correctness mechanism here — no
        additional locking is needed or added.
        """
        stmt = (
            update(WhatsAppOutboundSend)
            .where(
                WhatsAppOutboundSend.id == outbound_send_id,
                WhatsAppOutboundSend.status == OutboundSendStatus.QUEUED,
            )
            .values(
                status=OutboundSendStatus.SENDING,
                claimed_at=func.now(),
                attempt_count=WhatsAppOutboundSend.attempt_count + 1,
                updated_at=func.now(),
            )
            .returning(WhatsAppOutboundSend.id)
            .execution_options(synchronize_session=False)
        )
        if (await self._session.execute(stmt)).first() is None:
            return None
        return await self.get_by_id(outbound_send_id)

    async def mark_sent(self, outbound_send_id: uuid.UUID, *, wa_message_id: str) -> WhatsAppOutboundSend | None:
        """Atomic `SENDING -> SENT`, checkpointing `wa_message_id` in the
        same statement — the "immediate durable wamid checkpoint" the H3
        design calls for. Returns `None` (not an error) if the row wasn't
        `SENDING` (e.g. called twice, or the row was already resolved by
        something else). Does NOT create a `conversation_messages` row,
        call H4's reconciliation, or publish any realtime event — those
        belong to the worker that will eventually call this method (H3-3+),
        not to this method itself.
        """
        stmt = (
            update(WhatsAppOutboundSend)
            .where(
                WhatsAppOutboundSend.id == outbound_send_id,
                WhatsAppOutboundSend.status == OutboundSendStatus.SENDING,
            )
            .values(status=OutboundSendStatus.SENT, wa_message_id=wa_message_id, updated_at=func.now())
            .returning(WhatsAppOutboundSend.id)
            .execution_options(synchronize_session=False)
        )
        if (await self._session.execute(stmt)).first() is None:
            return None
        return await self.get_by_id(outbound_send_id)

    async def mark_failed(
        self,
        outbound_send_id: uuid.UUID,
        *,
        category: SendFailureCategory,
        error: str,
        next_retry_at: datetime | None = None,
    ) -> WhatsAppOutboundSend | None:
        """Atomic `SENDING -> FAILED`. `category` must be one of
        `SendFailureCategory`'s two values — there is no way to pass an
        ambiguous outcome here; use `mark_unknown` for that.

        `next_retry_at` is accepted ONLY for a category in
        `RETRYABLE_SEND_FAILURE_CATEGORIES` — passing it for
        `CONFIRMED_REJECTED_TERMINAL` raises `ValueError` rather than
        silently recording a retry time nothing will ever honor. Storing it
        does NOT transition this row back to `QUEUED` — see module
        docstring for why that requeue is a deliberately separate, not-yet-
        built primitive.
        """
        if next_retry_at is not None and category not in RETRYABLE_SEND_FAILURE_CATEGORIES:
            raise ValueError(
                f"next_retry_at is only meaningful for a retryable category, not {category.value}"
            )

        stmt = (
            update(WhatsAppOutboundSend)
            .where(
                WhatsAppOutboundSend.id == outbound_send_id,
                WhatsAppOutboundSend.status == OutboundSendStatus.SENDING,
            )
            .values(
                status=OutboundSendStatus.FAILED,
                last_error=_encode_last_error(category, error),
                next_retry_at=next_retry_at,
                updated_at=func.now(),
            )
            .returning(WhatsAppOutboundSend.id)
            .execution_options(synchronize_session=False)
        )
        if (await self._session.execute(stmt)).first() is None:
            return None
        return await self.get_by_id(outbound_send_id)

    async def requeue_failed(self, outbound_send_id: uuid.UUID, *, max_attempts: int) -> WhatsAppOutboundSend | None:
        """H3-6-B — atomic `FAILED -> QUEUED` requeue for a due, retryable,
        not-yet-exhausted row. The full eligibility predicate (`status`,
        `attempt_count < max_attempts`, `next_retry_at <= now`, retryable
        category) is re-checked inside this single atomic `UPDATE ... WHERE`
        — never a `SELECT` first and an `UPDATE` after, so two concurrent
        retry-sweep passes targeting the SAME row can never both succeed;
        the loser's statement simply matches zero rows and gets `None`
        back, same reasoning as `claim()`'s own WHERE-clause-is-the-lock
        approach.

        Preserves the row's identity: same `id`, same `idempotency_key`,
        and — critically — `attempt_count` is left untouched (`claim()` is
        the ONLY thing that ever increments it; a requeue is not a new
        attempt, it just makes the row eligible for the next one).
        `next_retry_at` is cleared (a `QUEUED` row has no scheduled retry
        time, same invariant every other `QUEUED` row already holds);
        `last_error` is deliberately left as-is — history of the last
        failure until the next actual attempt's outcome overwrites it.

        Returns `None` (not an error) if the row is no longer eligible —
        already requeued by a concurrent pass, attempt budget exhausted, not
        yet due, or not `FAILED` at all — every one of these is an expected,
        not exceptional, outcome for a sweep candidate that changed under it.
        """
        stmt = (
            update(WhatsAppOutboundSend)
            .where(
                WhatsAppOutboundSend.id == outbound_send_id,
                WhatsAppOutboundSend.status == OutboundSendStatus.FAILED,
                WhatsAppOutboundSend.attempt_count < max_attempts,
                WhatsAppOutboundSend.next_retry_at.is_not(None),
                WhatsAppOutboundSend.next_retry_at <= func.now(),
                or_(*(WhatsAppOutboundSend.last_error.startswith(p) for p in _RETRYABLE_LAST_ERROR_PREFIXES)),
            )
            .values(status=OutboundSendStatus.QUEUED, next_retry_at=None, updated_at=func.now())
            .returning(WhatsAppOutboundSend.id)
            .execution_options(synchronize_session=False)
        )
        if (await self._session.execute(stmt)).first() is None:
            return None
        return await self.get_by_id(outbound_send_id)

    async def delete_for_user(self, user_id: uuid.UUID) -> int:
        """H3-6-P0 — deletion saga step: deletes every outbound-send row
        (in ANY status — `QUEUED`/`SENDING`/`SENT`/`FAILED`/`UNKNOWN` alike,
        this table has no "safe to keep" status) belonging to `user_id`.
        Must run BEFORE `ConversationMessageRepository.delete_for_user` and
        `ConversationRepository.delete_for_user` — this row has un-cascaded
        FKs into BOTH `conversation_messages.id` (`conversation_message_id`)
        and `conversations.id` (`conversation_id`), so deleting either of
        those first, while a `whatsapp_outbound_sends` row still references
        it, raises a Postgres FK `IntegrityError`. Filters on this table's
        own `user_id` column directly (the same authoritative ownership
        boundary `queue_outbound_send`'s idempotency check already uses),
        not through a `conversation_id` join — simpler and correct, since
        `user_id` is always the send's actual owner regardless of the
        conversation's own lifecycle. Idempotent — a repeat call for a user
        with nothing left is a safe no-op (returns 0), same as every other
        `delete_for_user` in this saga.
        """
        stmt = delete(WhatsAppOutboundSend).where(WhatsAppOutboundSend.user_id == user_id)
        result = await self._session.execute(stmt)
        await self._session.flush()
        return result.rowcount or 0

    async def mark_unknown(self, outbound_send_id: uuid.UUID, *, reason: str) -> WhatsAppOutboundSend | None:
        """Atomic `SENDING -> UNKNOWN`. Terminal — as of H3-6-C, this is one
        of two methods in this repository that reach `UNKNOWN` (the other
        being `recover_stale_sending`, below, for a claim abandoned long
        enough to no longer trust) — nothing in this repository ever
        transitions a row OUT of `UNKNOWN` either way. `reason` is stored
        as-is in `last_error` (never category-prefixed — `parse_failure_category`
        deliberately returns `None` for it, since an ambiguous outcome has
        no `SendFailureCategory`), preserving enough information for a
        future ops/admin tool (not built in this phase) to investigate.
        """
        stmt = (
            update(WhatsAppOutboundSend)
            .where(
                WhatsAppOutboundSend.id == outbound_send_id,
                WhatsAppOutboundSend.status == OutboundSendStatus.SENDING,
            )
            .values(status=OutboundSendStatus.UNKNOWN, last_error=reason, updated_at=func.now())
            .returning(WhatsAppOutboundSend.id)
            .execution_options(synchronize_session=False)
        )
        if (await self._session.execute(stmt)).first() is None:
            return None
        return await self.get_by_id(outbound_send_id)

    async def list_stale_sending(self, *, stale_before: datetime, limit: int = 100) -> list[WhatsAppOutboundSend]:
        """H3-6-C — the worker's stale-recovery polling query: `SENDING`
        rows whose claim (`claimed_at`) is old enough to be considered
        abandoned (a worker crash, kill, or hung Meta call that never
        returned an outcome). Most-stale first.

        Purely a read, same "list vs. atomically transition" split as
        `list_queued`/`claim` and `list_retry_due`/`requeue_failed` —
        `recover_stale_sending` (below) is what actually decides which
        candidate wins if two sweeps overlap; this method claims nothing.
        """
        stmt = (
            select(WhatsAppOutboundSend)
            .where(
                WhatsAppOutboundSend.status == OutboundSendStatus.SENDING,
                WhatsAppOutboundSend.claimed_at.is_not(None),
                WhatsAppOutboundSend.claimed_at <= stale_before,
            )
            .order_by(WhatsAppOutboundSend.claimed_at)
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def recover_stale_sending(
        self, outbound_send_id: uuid.UUID, *, stale_before: datetime
    ) -> WhatsAppOutboundSend | None:
        """H3-6-C — atomic `SENDING -> UNKNOWN` recovery for a claim
        abandoned long enough ago (`claimed_at <= stale_before`) to no
        longer trust: `claimed_at` only proves a worker STARTED this
        attempt, never whether the Meta call was ever transmitted,
        accepted, or responded to before that worker died, was killed, or
        lost its connection. Recovering to `UNKNOWN` — NEVER back to
        `QUEUED` — is the same conservative rule H3 has enforced from the
        start for every genuinely ambiguous outcome (see `mark_unknown`'s
        own docstring): a stale claim is structurally indistinguishable
        from any other AMBIGUOUS case, so resending under it risks a
        duplicate Meta message exactly the way retrying a genuine `UNKNOWN`
        would.

        The full eligibility predicate (`status`, `claimed_at IS NOT NULL`,
        `claimed_at <= stale_before`) is re-checked inside this single
        atomic `UPDATE ... WHERE` — never a `SELECT` first and an `UPDATE`
        after — so two concurrent recovery sweeps targeting the SAME row
        can never both succeed; the loser's statement matches zero rows and
        gets `None` back, same reasoning as `claim()`/`requeue_failed()`.

        Preserves the row's identity and history exactly like
        `mark_unknown` does: same `id`, same `idempotency_key`,
        `attempt_count` left untouched, no `next_retry_at` set (an
        `UNKNOWN` row is never auto-retried), no new row ever created.
        Returns `None` (not an error) if the row is no longer eligible —
        already recovered by a concurrent pass, re-claimed, or resolved to
        a real outcome in the meantime — every one of these is expected,
        not exceptional.
        """
        stmt = (
            update(WhatsAppOutboundSend)
            .where(
                WhatsAppOutboundSend.id == outbound_send_id,
                WhatsAppOutboundSend.status == OutboundSendStatus.SENDING,
                WhatsAppOutboundSend.claimed_at.is_not(None),
                WhatsAppOutboundSend.claimed_at <= stale_before,
            )
            .values(
                status=OutboundSendStatus.UNKNOWN,
                last_error=STALE_SENDING_RECOVERY_REASON,
                updated_at=func.now(),
            )
            .returning(WhatsAppOutboundSend.id)
            .execution_options(synchronize_session=False)
        )
        if (await self._session.execute(stmt)).first() is None:
            return None
        return await self.get_by_id(outbound_send_id)
