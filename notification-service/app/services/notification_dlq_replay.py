"""Unified Notifications Phase 2 (E3): inspect `notification_events.dlq` and replay ONE message.

Operator tooling only — nothing here runs inside the consumer. The CLI in
`app/workers/notification_dlq_tool.py` wires this module to RabbitMQ (aio-pika)
and to Redis; the logic lives here, against two small interfaces
(`DlqBroker` and `ReplayLedger`), so tests can drive it with in-memory fakes.

How one message is selected without consuming any other
---------------------------------------------------------
`notification_events.dlq` is a classic queue that nothing consumes. A *scan*
opens its own channel, reads the ready count with a passive declare, then
takes every message with `basic.get` WITHOUT acknowledging it, so the broker
keeps each one and only marks it as held by this channel. Closing the
channel hands every held message back to the queue in its original position
(classic-queue behaviour); the only visible trace is that RabbitMQ sets the
`redelivered` flag on each one. Body, properties, headers and order do not
change. A scan refuses to start when the queue holds more than `max_scan`
messages, and it is only "complete" when the broker answered "empty" before
`max_scan` was reached.

The stable message id is the event's own `event_id` (a UUID in the JSON
body, set by the publisher). There is no AMQP `message_id`. A replay
requires a complete scan in which exactly one message has that `event_id`.

How a replay runs
-----------------
1. Take the tool lock in the ledger (one DLQ operation at a time).
2. Complete scan; exactly one match; the body validates against the current
   event schema (otherwise it would only be dead-lettered again).
3. Ledger state `publishing`, then publish an exact copy of the body to
   `notification_events` through the default exchange (routing key = queue
   name, mandatory, publisher confirms). NOT to `sendlo.events`, which would
   deliver the event to every other service's queue again.
4. Only after the broker confirmed the copy: acknowledge the original.
5. Close the channel (every other message goes back untouched), rescan and
   confirm that the original is gone.

The copy keeps the body byte for byte (same `event_id`, `occurred_at`,
payload), `content_type` and `correlation_id`, so the consumer validates it
exactly as before and its database idempotency (partial unique indexes on
`notification_deliveries`) still applies. It gains three headers:
`sendlo-dlq-replay-id`, `sendlo-dlq-replay-count`, `sendlo-dlq-replayed-at`.

This is at-least-once, not exactly-once: see `docs/operations/runbook.md`
§5.8 for the residual duplicate risk.

`inspect` and `status` take the same lock as `replay` for as long as they
hold messages: a scan holds every message it reads, so a concurrent scan
would hide messages from the other operation (a replay could miss a second
copy, or its verification could miss the original).
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import IntEnum
from typing import Any, Protocol

from pydantic import ValidationError

from sendlo_shared.event_bus import EVENT_REGISTRY, AuthSecurityEvent, AuthSessionRevokedEvent
from sendlo_shared.logging import get_logger

logger = get_logger("notification-service.notification_dlq_replay")

REPLAY_ID_HEADER = "sendlo-dlq-replay-id"
REPLAY_COUNT_HEADER = "sendlo-dlq-replay-count"
REPLAYED_AT_HEADER = "sendlo-dlq-replayed-at"
_OWN_HEADERS = frozenset({REPLAY_ID_HEADER, REPLAY_COUNT_HEADER, REPLAYED_AT_HEADER})

DEFAULT_MAX_SCAN = 1000
MAX_MAX_SCAN = 5000
DEFAULT_PAGE_LIMIT = 20
MAX_PAGE_LIMIT = 100
LOCK_TTL_SECONDS = 600
MAX_HISTORY_ENTRIES = 20
MAX_SCHEMA_ERRORS = 3

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
# Operator handle: a short name, never an email address or free text.
_OPERATOR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ERROR_TYPE_RE = re.compile(r"^[a-z_]{1,64}$")
_DEATH_REASONS = frozenset({"rejected", "expired", "maxlen", "delivery_limit"})

SIDE_EFFECT_DEVICE_TOKENS = "invalidates_all_device_tokens"


class ExitCode(IntEnum):
    """Result codes of the CLI, also returned in its JSON as `exit_code`."""

    OK = 0
    USAGE = 2
    UNKNOWN_ID = 3
    AMBIGUOUS_ID = 4
    REFUSED = 5
    PUBLISH_FAILED = 6
    ACK_UNCONFIRMED = 7
    UNAVAILABLE = 8
    PUBLISH_UNKNOWN = 9
    REJECTED_AFTER_REPLAY = 10
    INTERNAL_ERROR = 11


class LedgerState:
    PUBLISHING = "publishing"
    PUBLISH_FAILED = "publish_failed"
    PUBLISH_UNKNOWN = "publish_unknown"
    PUBLISHED = "published"
    ACK_UNCONFIRMED = "ack_unconfirmed"
    COMPLETED = "completed"
    REJECTED_AFTER_REPLAY = "rejected_after_replay"


# A previous attempt in one of these states may have put a copy on the queue
# whose outcome is unknown: replaying again could deliver the event twice.
UNRESOLVED_STATES = frozenset(
    {LedgerState.PUBLISHING, LedgerState.PUBLISH_UNKNOWN, LedgerState.PUBLISHED, LedgerState.ACK_UNCONFIRMED}
)
# A previous attempt delivered a copy. Repeat only for the dead-lettered copy itself.
REPLAYED_STATES = frozenset({LedgerState.COMPLETED, LedgerState.REJECTED_AFTER_REPLAY})


class PublishRejected(Exception):
    """The broker definitely did NOT enqueue the copy: it was returned as unroutable.

    A negative confirm (`basic.nack`) is NOT this: RabbitMQ sends one after an
    internal queue error, when the copy's fate is uncertain. Adapters let that
    propagate, and it is reported as `publish_outcome_unknown`.
    """


class BrokerError(Exception):
    """Raised by a broker adapter for a broker-side failure it has already classified."""


_BROKER_ERROR_MODULES = frozenset({"aio_pika", "aiormq", "pamqp"})


def _is_broker_error(exc: BaseException) -> bool:
    """Connection, timeout and AMQP errors; anything else is an internal error of this tool."""
    if isinstance(exc, BrokerError | ConnectionError | OSError | TimeoutError | asyncio.TimeoutError):
        return True
    return type(exc).__module__.split(".", 1)[0] in _BROKER_ERROR_MODULES


@dataclass(frozen=True)
class DlqMessage:
    """One DLQ message held (not acknowledged) by the current broker session."""

    body: bytes
    headers: dict[str, Any]
    content_type: str | None
    correlation_id: str | None
    handle: Any = None


class DlqBrokerSession(Protocol):
    async def ready_count(self, queue: str) -> int:
        """Passive declare: the number of ready messages. Never creates a queue."""

    async def get(self, queue: str) -> DlqMessage | None:
        """`basic.get` without acknowledgement; None when the queue is empty."""

    async def publish_to_queue(
        self, queue: str, *, body: bytes, content_type: str | None, correlation_id: str | None, headers: dict
    ) -> None:
        """Publish through the default exchange and wait for the broker's confirm.

        Raises `PublishRejected` only when the broker definitely did not
        enqueue the message; any other exception means the outcome is unknown.
        """

    async def ack(self, message: DlqMessage) -> None: ...


class DlqBroker(Protocol):
    def session(self) -> AbstractAsyncContextManager[DlqBrokerSession]:
        """A fresh channel. Leaving the context closes it, which returns every
        message still held by it to the queue. Leaving it never raises: a
        failed close is not an error here, the broker returns held messages
        when the connection drops anyway."""


class ReplayLedger(Protocol):
    async def acquire_lock(self, token: str, ttl_seconds: int) -> bool: ...

    async def release_lock(self, token: str) -> None: ...

    async def get(self, event_id: str) -> dict | None: ...

    async def put(self, event_id: str, record: dict) -> None: ...


# ---------------------------------------------------------------- validation


def normalize_event_id(raw: str | None) -> str | None:
    """The canonical lower-case UUID, or None when `raw` is not a hyphenated UUID."""
    if not isinstance(raw, str) or not _UUID_RE.match(raw):
        return None
    return str(uuid.UUID(raw))


def is_valid_operator(raw: str | None) -> bool:
    return isinstance(raw, str) and bool(_OPERATOR_RE.match(raw))


def _error_class(exc: BaseException) -> str:
    # The class name only: exception messages can carry broker URLs or payload text.
    return re.sub(r"[^A-Za-z0-9_]", "", type(exc).__name__)[:64] or "Exception"


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


# ---------------------------------------------------------------- summaries


@dataclass(frozen=True)
class MessageSummary:
    """What may be shown about one DLQ message: no payload, no personal data."""

    event_id: str | None
    event_id_status: str
    event_name: str | None
    occurred_at: str | None
    first_dead_lettered_at: str | None
    death_count: int | None
    death_reason: str | None
    dead_lettered_from: str | None
    replay_count: int
    last_replay_id: str | None
    schema_status: str
    schema_errors: tuple[dict, ...]
    failure_category: str
    side_effects: tuple[str, ...]

    def to_dict(self) -> dict:
        return {
            "event_id": self.event_id,
            "event_id_status": self.event_id_status,
            "event_name": self.event_name,
            "occurred_at": self.occurred_at,
            "first_dead_lettered_at": self.first_dead_lettered_at,
            "death_count": self.death_count,
            "death_reason": self.death_reason,
            "dead_lettered_from": self.dead_lettered_from,
            "replay_count": self.replay_count,
            "last_replay_id": self.last_replay_id,
            "schema_status": self.schema_status,
            "schema_errors": list(self.schema_errors),
            "failure_category": self.failure_category,
            "exception_class": None,
            "side_effects": list(self.side_effects),
        }


class _MalformedHeader(Exception):
    """A header RabbitMQ or this tool would never write in this shape."""


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            raise _MalformedHeader from None
    if isinstance(value, str):
        return value
    raise _MalformedHeader


def _header_int(headers: dict, name: str) -> int:
    value = headers.get(name)
    if value is None:
        return 0
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 1_000_000:
        return value
    raise _MalformedHeader


def _death_info(headers: dict, source_queue: str) -> tuple[str | None, int | None, str | None, str | None]:
    deaths = headers.get("x-death")
    if deaths is None:
        return None, None, None, None
    if not isinstance(deaths, list | tuple):
        raise _MalformedHeader
    if not deaths:
        return None, None, None, None
    times: list[datetime] = []
    total = 0
    for entry in deaths:
        if not isinstance(entry, dict):
            raise _MalformedHeader
        when = entry.get("time")
        if when is not None:
            if not isinstance(when, datetime):
                raise _MalformedHeader
            times.append(when if when.tzinfo else when.replace(tzinfo=UTC))
        count = entry.get("count")
        if count is not None:
            if not isinstance(count, int) or isinstance(count, bool) or count < 0:
                raise _MalformedHeader
            total += count
    reason = _text(deaths[0].get("reason"))
    queue = _text(deaths[0].get("queue"))
    return (
        _iso(min(times)) if times else None,
        total or None,
        (reason if reason in _DEATH_REASONS else "other") if reason is not None else None,
        (source_queue if queue == source_queue else "other") if queue is not None else None,
    )


def _replay_id(headers: dict) -> str | None:
    raw = _text(headers.get(REPLAY_ID_HEADER))
    if raw is None:
        return None
    replay_id = normalize_event_id(raw)
    if replay_id is None:
        raise _MalformedHeader
    return replay_id


def _safe_schema_errors(event_cls: type, exc: ValidationError) -> tuple[dict, ...]:
    fields = set(getattr(event_cls, "model_fields", {}))
    errors = []
    for err in exc.errors()[:MAX_SCHEMA_ERRORS]:
        err_type = err.get("type")
        loc: list[str | int] = []
        for i, part in enumerate(err.get("loc", ())):
            if isinstance(part, int):
                loc.append(part)
            elif i == 0 and part in fields:
                loc.append(part)
            else:
                # Deeper keys can come from the payload itself (dict fields): never echo them.
                loc.append("*")
        errors.append({"type": err_type if isinstance(err_type, str) and _ERROR_TYPE_RE.match(err_type) else "other",
                       "loc": loc})
    return tuple(errors)


_FAILURE_CATEGORIES = {
    "malformed_body": "malformed_body",
    "unknown_event": "unknown_event",
    "invalid": "validation_error",
    # The consumer accepted the schema, so the handler itself failed. The
    # exception class is not stored in a dead-lettered message: see the
    # consumer's `rabbitmq.consume.handler_failed` log line.
    "valid": "handler_error",
    # Headers in a shape neither RabbitMQ nor this tool writes, or an error
    # while reading the message: shown, never replayed.
    "unparseable": "unparseable",
}


def _unparseable(event_id: str | None = None, id_status: str = "missing", event_name: str | None = None,
                 occurred_at: str | None = None) -> MessageSummary:
    return MessageSummary(
        event_id=event_id, event_id_status=id_status, event_name=event_name, occurred_at=occurred_at,
        first_dead_lettered_at=None, death_count=None, death_reason=None, dead_lettered_from=None,
        replay_count=0, last_replay_id=None, schema_status="unparseable", schema_errors=(),
        failure_category="unparseable", side_effects=(),
    )


def summarize(
    message: DlqMessage, *, source_queue: str, session_ending_actions: Iterable[str] = ()
) -> MessageSummary:
    """Never raises: a message that cannot be read is summarized as `unparseable`,
    so one odd message cannot abort a scan of all the others."""
    try:
        return _summarize(message, source_queue=source_queue, session_ending_actions=session_ending_actions)
    except Exception:  # noqa: BLE001 - deliberately total; the message's content is never logged
        return _unparseable()


def _summarize(message: DlqMessage, *, source_queue: str, session_ending_actions: Iterable[str]) -> MessageSummary:
    try:
        payload = json.loads(message.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, AttributeError):
        payload = None

    event_id = id_status = event_name = occurred_at = event_cls = None
    if isinstance(payload, dict):
        raw_id = payload.get("event_id")
        event_id = normalize_event_id(raw_id)
        id_status = "ok" if event_id else ("missing" if raw_id is None else "malformed")

        raw_name = payload.get("event_name")
        event_cls = EVENT_REGISTRY.get(raw_name) if isinstance(raw_name, str) else None
        event_name = raw_name if event_cls is not None else ("<unrecognised>" if raw_name is not None else None)

        raw_occurred = payload.get("occurred_at")
        if isinstance(raw_occurred, str) and len(raw_occurred) <= 64:
            try:
                occurred_at = _iso(datetime.fromisoformat(raw_occurred.replace("Z", "+00:00")))
            except ValueError:
                occurred_at = None

    headers = message.headers if message.headers is not None else {}
    try:
        if not isinstance(headers, dict):
            raise _MalformedHeader
        first_dead, death_count, death_reason, dead_from = _death_info(headers, source_queue)
        replay_count = _header_int(headers, REPLAY_COUNT_HEADER)
        last_replay_id = _replay_id(headers)
    except _MalformedHeader:
        return _unparseable(event_id, id_status or "missing", event_name, occurred_at)

    def _result(schema_status, schema_errors=(), side_effects=()):
        return MessageSummary(
            event_id=event_id,
            event_id_status=id_status or "missing",
            event_name=event_name,
            occurred_at=occurred_at,
            first_dead_lettered_at=first_dead,
            death_count=death_count,
            death_reason=death_reason,
            dead_lettered_from=dead_from,
            replay_count=replay_count,
            last_replay_id=last_replay_id,
            schema_status=schema_status,
            schema_errors=tuple(schema_errors),
            failure_category=_FAILURE_CATEGORIES[schema_status],
            side_effects=tuple(side_effects),
        )

    if not isinstance(payload, dict):
        return _result("malformed_body")
    if event_cls is None:
        return _result("unknown_event")
    try:
        event = event_cls.model_validate(payload)
    except ValidationError as exc:
        return _result("invalid", _safe_schema_errors(event_cls, exc))

    side_effects = ()
    if isinstance(event, AuthSecurityEvent) and event.action in set(session_ending_actions):
        side_effects = (SIDE_EFFECT_DEVICE_TOKENS,)
    # M-A Phase 2: switches off the device registrations of the ended sessions; replaying it needs the same
    # explicit confirmation.
    if isinstance(event, AuthSessionRevokedEvent):
        side_effects = (SIDE_EFFECT_DEVICE_TOKENS,)
    return _result("valid", side_effects=side_effects)


# ---------------------------------------------------------------- scanning


@dataclass
class ScanResult:
    ready_count: int
    messages: list[DlqMessage]
    complete: bool
    too_large: bool


async def scan(session: DlqBrokerSession, queue: str, *, max_scan: int, allow_partial: bool) -> ScanResult:
    """Hold up to `max_scan` messages of `queue` without acknowledging any of them.

    The caller's session must be closed afterwards (leaving `broker.session()`
    does that), which returns every held message to the queue.
    """
    ready = await session.ready_count(queue)
    if ready > max_scan and not allow_partial:
        return ScanResult(ready_count=ready, messages=[], complete=False, too_large=True)
    held: list[DlqMessage] = []
    complete = False
    # One extra get tells "exactly max_scan messages" from "more than max_scan".
    while len(held) <= max_scan:
        message = await session.get(queue)
        if message is None:
            complete = True
            break
        held.append(message)
    return ScanResult(ready_count=ready, messages=held[:max_scan], complete=complete, too_large=ready > max_scan)


# ---------------------------------------------------------------- inspection


def _failure(exc: BaseException) -> tuple[ExitCode, str]:
    """Broker trouble is `broker_unavailable`; anything else is this tool's own `internal_error`."""
    if _is_broker_error(exc):
        return ExitCode.UNAVAILABLE, "broker_unavailable"
    return ExitCode.INTERNAL_ERROR, "internal_error"


async def _release_lock(ledger: ReplayLedger, token: str) -> None:
    """Releases only this operation's own lock (the ledger compares the token)."""
    try:
        await ledger.release_lock(token)
    except Exception as exc:  # noqa: BLE001 - the lock expires on its own
        logger.warning("notification_dlq.lock_release_failed", extra={"error_class": _error_class(exc)})


async def inspect_dlq(
    broker: DlqBroker,
    ledger: ReplayLedger,
    *,
    dlq: str,
    source_queue: str,
    limit: int = DEFAULT_PAGE_LIMIT,
    offset: int = 0,
    max_scan: int = DEFAULT_MAX_SCAN,
    session_ending_actions: Iterable[str] = (),
) -> tuple[ExitCode, dict]:
    """Read-only listing. Acknowledges, rejects, publishes and deletes nothing.

    Takes the DLQ lock for the duration of the scan, so it never runs while a
    replay holds messages (and no replay starts while it does). Without Redis
    it still lists, with a warning: replay itself refuses to run without Redis.
    """
    result: dict[str, Any] = {"action": "inspect", "queue": dlq}
    token = str(uuid.uuid4())
    try:
        locked: bool | None = await ledger.acquire_lock(token, LOCK_TTL_SECONDS)
    except Exception as exc:  # noqa: BLE001
        locked = None
        result["lock_error_class"] = _error_class(exc)
    if locked is False:
        logger.info("notification_dlq.inspect_refused", extra={"queue": dlq, "reason": "lock_held"})
        return ExitCode.REFUSED, {**result, "result": "another_dlq_operation_in_progress",
                                   "exit_code": int(ExitCode.REFUSED)}
    result["lock"] = "held" if locked else "unavailable"
    if not locked:
        result["warning"] = (
            "the DLQ lock could not be checked (Redis unavailable): if a replay is running, this listing "
            "may be incomplete and may disturb it"
        )
    try:
        async with broker.session() as session:
            scanned = await scan(session, dlq, max_scan=max_scan, allow_partial=True)
            summaries = [
                summarize(m, source_queue=source_queue, session_ending_actions=session_ending_actions)
                for m in scanned.messages
            ]
    except Exception as exc:  # noqa: BLE001 - reported by class name only
        code, outcome = _failure(exc)
        logger.warning("notification_dlq.inspect_failed",
                       extra={"queue": dlq, "outcome": outcome, "error_class": _error_class(exc)})
        return code, {**result, "result": outcome, "error_class": _error_class(exc), "exit_code": int(code)}
    finally:
        if locked:
            await _release_lock(ledger, token)

    id_counts = Counter(s.event_id for s in summaries if s.event_id)
    page = summaries[offset : offset + limit]
    messages = []
    for position, summary in enumerate(page, start=offset + 1):
        entry = summary.to_dict()
        entry["position"] = position
        entry["copies_in_dlq"] = id_counts.get(summary.event_id, 0) if summary.event_id else None
        messages.append(entry)
    result.update(
        {
            "result": "ok",
            "exit_code": int(ExitCode.OK),
            "ready_count": scanned.ready_count,
            "scanned": len(summaries),
            "scan_complete": scanned.complete,
            "offset": offset,
            "limit": limit,
            "returned": len(messages),
            "next_offset": offset + limit if offset + limit < len(summaries) else None,
            "by_event_name": dict(sorted(Counter(s.event_name or "<missing>" for s in summaries).items())),
            "duplicate_event_ids": sum(1 for c in id_counts.values() if c > 1),
            "unparseable": sum(1 for s in summaries if s.schema_status == "unparseable"),
            "messages": messages,
            "note": "exception classes are not stored in dead-lettered messages; see the consumer's "
            "rabbitmq.consume.handler_failed log line for the original failure",
        }
    )
    logger.info(
        "notification_dlq.inspect",
        extra={"queue": dlq, "ready_count": scanned.ready_count, "scanned": len(summaries),
               "scan_complete": scanned.complete, "lock": result["lock"]},
    )
    return ExitCode.OK, result


# ---------------------------------------------------------------- status


def _public_record(record: dict | None) -> dict | None:
    if record is None:
        return None
    return {k: record.get(k) for k in ("state", "event_name", "replay_id", "replay_count", "started_at",
                                       "updated_at", "history")}


async def replay_status(
    broker: DlqBroker,
    ledger: ReplayLedger,
    *,
    dlq: str,
    source_queue: str,
    event_id: str,
    max_scan: int = DEFAULT_MAX_SCAN,
) -> tuple[ExitCode, dict]:
    """Read-only: the ledger record for `event_id` and the DLQ messages that carry it.

    Needs Redis (the record lives there) and takes the DLQ lock while it scans.
    """
    result: dict[str, Any] = {"action": "status", "queue": dlq}
    canonical = normalize_event_id(event_id)
    if canonical is None:
        return ExitCode.USAGE, {**result, "result": "malformed_event_id", "exit_code": int(ExitCode.USAGE)}
    result["event_id"] = canonical
    token = str(uuid.uuid4())
    try:
        locked = await ledger.acquire_lock(token, LOCK_TTL_SECONDS)
    except Exception as exc:  # noqa: BLE001
        return ExitCode.UNAVAILABLE, {**result, "result": "ledger_unavailable", "error_class": _error_class(exc),
                                       "exit_code": int(ExitCode.UNAVAILABLE)}
    if not locked:
        return ExitCode.REFUSED, {**result, "result": "another_dlq_operation_in_progress",
                                   "exit_code": int(ExitCode.REFUSED)}
    try:
        try:
            record = await ledger.get(canonical)
        except Exception as exc:  # noqa: BLE001
            return ExitCode.UNAVAILABLE, {**result, "result": "ledger_unavailable",
                                           "error_class": _error_class(exc), "exit_code": int(ExitCode.UNAVAILABLE)}
        try:
            async with broker.session() as session:
                scanned = await scan(session, dlq, max_scan=max_scan, allow_partial=True)
                matches = [
                    s for s in (summarize(m, source_queue=source_queue) for m in scanned.messages)
                    if s.event_id == canonical
                ]
        except Exception as exc:  # noqa: BLE001
            code, outcome = _failure(exc)
            return code, {**result, "result": outcome, "error_class": _error_class(exc),
                          "ledger": _public_record(record), "exit_code": int(code)}
    finally:
        await _release_lock(ledger, token)
    ledger_replay_id = (record or {}).get("replay_id")
    copies = [
        {
            "replay_count": s.replay_count,
            "last_replay_id": s.last_replay_id,
            "is_latest_replayed_copy": bool(ledger_replay_id) and s.last_replay_id == ledger_replay_id,
            "schema_status": s.schema_status,
            "first_dead_lettered_at": s.first_dead_lettered_at,
        }
        for s in matches
    ]
    code = ExitCode.OK if (record or copies) else ExitCode.UNKNOWN_ID
    result.update(
        {
            "result": "ok" if code == ExitCode.OK else "unknown_event_id",
            "exit_code": int(code),
            "scan_complete": scanned.complete,
            "ledger": _public_record(record),
            "dlq_copies": copies,
            "rejected_after_replay": any(c["is_latest_replayed_copy"] for c in copies),
        }
    )
    return code, result


# ---------------------------------------------------------------- replay


@dataclass
class _Attempt:
    event_id: str
    operator: str
    replay_id: str
    started_at: str
    event_name: str | None = None
    replay_count: int = 0
    previous: dict | None = None
    ledger_write_failed: bool = False


def _utcnow() -> datetime:
    return datetime.now(UTC)


async def replay_one(
    broker: DlqBroker,
    ledger: ReplayLedger,
    *,
    dlq: str,
    target_queue: str,
    event_id: str | None,
    operator: str | None,
    replayable_event_names: Iterable[str],
    session_ending_actions: Iterable[str] = (),
    allow_repeat: bool = False,
    confirm_device_token_invalidation: bool = False,
    max_scan: int = DEFAULT_MAX_SCAN,
    now: Callable[[], datetime] = _utcnow,
    new_replay_id: Callable[[], str] = lambda: str(uuid.uuid4()),
) -> tuple[ExitCode, dict]:
    """Replay the single DLQ message whose body carries `event_id` to `target_queue`.

    Never retries by itself, never touches any other message, and never
    acknowledges the original before the broker confirmed the copy.
    """
    base: dict[str, Any] = {"action": "replay", "queue": dlq, "target_queue": target_queue}

    def finish(code: ExitCode, outcome: str, **extra) -> tuple[ExitCode, dict]:
        out = {**base, **extra, "result": outcome, "exit_code": int(code)}
        logger.info(
            "notification_dlq.replay",
            extra={
                "audit_action": "notification_dlq.replay",
                "queue": dlq,
                "target_queue": target_queue,
                "event_id": base.get("event_id"),
                "event_name": base.get("event_name"),
                "replay_id": base.get("replay_id"),
                "operator": base.get("operator"),
                "outcome": outcome,
                "exit_code": int(code),
                "error_class": extra.get("error_class"),
            },
        )
        return code, out

    canonical = normalize_event_id(event_id)
    if canonical is None:
        return finish(ExitCode.USAGE, "malformed_event_id" if event_id else "missing_event_id")
    base["event_id"] = canonical
    if not is_valid_operator(operator):
        return finish(ExitCode.USAGE, "invalid_operator")
    base["operator"] = operator

    lock_token = str(uuid.uuid4())
    try:
        locked = await ledger.acquire_lock(lock_token, LOCK_TTL_SECONDS)
    except Exception as exc:  # noqa: BLE001 - fail closed without Redis
        return finish(ExitCode.UNAVAILABLE, "ledger_unavailable", error_class=_error_class(exc))
    if not locked:
        return finish(ExitCode.REFUSED, "another_dlq_operation_in_progress")

    try:
        return await _replay_locked(
            broker, ledger, base, finish,
            dlq=dlq, target_queue=target_queue, event_id=canonical, operator=operator,
            replayable_event_names=frozenset(replayable_event_names),
            session_ending_actions=frozenset(session_ending_actions),
            allow_repeat=allow_repeat, confirm_device_token_invalidation=confirm_device_token_invalidation,
            max_scan=max_scan, now=now, new_replay_id=new_replay_id,
        )
    finally:
        await _release_lock(ledger, lock_token)


async def _put(ledger: ReplayLedger, attempt: _Attempt, state: str, now: Callable[[], datetime],
               outcome: str | None = None) -> bool:
    history = list((attempt.previous or {}).get("history") or [])
    if outcome is not None:
        history.append({"at": _iso(now()), "replay_id": attempt.replay_id, "operator": attempt.operator,
                        "outcome": outcome})
    record = {
        "event_id": attempt.event_id,
        "event_name": attempt.event_name,
        "state": state,
        "replay_id": attempt.replay_id,
        "replay_count": attempt.replay_count,
        "operator": attempt.operator,
        "started_at": attempt.started_at,
        "updated_at": _iso(now()),
        "history": history[-MAX_HISTORY_ENTRIES:],
    }
    try:
        await ledger.put(attempt.event_id, record)
        return True
    except Exception as exc:  # noqa: BLE001
        attempt.ledger_write_failed = True
        logger.warning("notification_dlq.ledger_write_failed",
                       extra={"event_id": attempt.event_id, "state": state, "error_class": _error_class(exc)})
        return False


async def _replay_locked(
    broker, ledger, base, finish, *, dlq, target_queue, event_id, operator, replayable_event_names,
    session_ending_actions, allow_repeat, confirm_device_token_invalidation, max_scan, now, new_replay_id,
) -> tuple[ExitCode, dict]:
    try:
        previous = await ledger.get(event_id)
    except Exception as exc:  # noqa: BLE001
        return finish(ExitCode.UNAVAILABLE, "ledger_unavailable", error_class=_error_class(exc))
    previous_state = (previous or {}).get("state")
    if previous_state:
        base["previous_state"] = previous_state

    attempt: _Attempt | None = None
    original_summary: MessageSummary | None = None
    published = False
    ack_error: str | None = None
    try:
        async with broker.session() as session:
            # Both queues must already exist: passive declares, nothing is created.
            await session.ready_count(target_queue)
            scanned = await scan(session, dlq, max_scan=max_scan, allow_partial=False)
            if scanned.too_large:
                return finish(ExitCode.REFUSED, "dlq_larger_than_max_scan", ready_count=scanned.ready_count)
            if not scanned.complete:
                return finish(ExitCode.REFUSED, "scan_incomplete", ready_count=scanned.ready_count)

            matches = []
            for message in scanned.messages:
                summary = summarize(message, source_queue=target_queue, session_ending_actions=session_ending_actions)
                if summary.event_id == event_id:
                    matches.append((message, summary))
            if not matches:
                return finish(ExitCode.UNKNOWN_ID, "unknown_event_id", scanned=len(scanned.messages))
            if len(matches) > 1:
                return finish(ExitCode.AMBIGUOUS_ID, "ambiguous_event_id", copies_in_dlq=len(matches))

            original, original_summary = matches[0]
            base["event_name"] = original_summary.event_name
            if original_summary.schema_status != "valid":
                return finish(ExitCode.REFUSED, f"schema_{original_summary.schema_status}",
                              schema_errors=list(original_summary.schema_errors))
            if original_summary.event_name not in replayable_event_names:
                return finish(ExitCode.REFUSED, "event_not_bound_to_target_queue")
            if original_summary.side_effects and not confirm_device_token_invalidation:
                return finish(ExitCode.REFUSED, "side_effect_confirmation_required",
                              side_effects=list(original_summary.side_effects))

            if previous_state in UNRESOLVED_STATES:
                return finish(ExitCode.REFUSED, "previous_replay_unresolved")
            if previous_state in REPLAYED_STATES:
                is_rejected_copy = (
                    original_summary.last_replay_id is not None
                    and original_summary.last_replay_id == (previous or {}).get("replay_id")
                )
                if not (allow_repeat and is_rejected_copy):
                    return finish(ExitCode.REFUSED, "already_replayed",
                                  repeat_allowed_with_flag=is_rejected_copy)

            replayed_at = now()
            attempt = _Attempt(
                event_id=event_id,
                operator=operator,
                replay_id=new_replay_id(),
                started_at=_iso(replayed_at),
                event_name=original_summary.event_name,
                replay_count=original_summary.replay_count + 1,
                previous=previous,
            )
            base["replay_id"] = attempt.replay_id
            base["replay_count"] = attempt.replay_count
            if not await _put(ledger, attempt, LedgerState.PUBLISHING, now):
                return finish(ExitCode.UNAVAILABLE, "ledger_unavailable", published=False)

            headers = {
                k: v for k, v in (original.headers or {}).items()
                if not k.startswith("x-") and k not in _OWN_HEADERS
            }
            headers.update({
                REPLAY_ID_HEADER: attempt.replay_id,
                REPLAY_COUNT_HEADER: attempt.replay_count,
                REPLAYED_AT_HEADER: _iso(replayed_at),
            })
            try:
                await session.publish_to_queue(
                    target_queue,
                    body=original.body,
                    content_type=original.content_type,
                    correlation_id=original.correlation_id,
                    headers=headers,
                )
            except PublishRejected as exc:
                await _put(ledger, attempt, LedgerState.PUBLISH_FAILED, now, outcome="publish_failed")
                return finish(ExitCode.PUBLISH_FAILED, "publish_failed", published=False, original_preserved=True,
                              error_class=_error_class(exc))
            except Exception as exc:  # noqa: BLE001 - the copy may or may not be on the queue
                await _put(ledger, attempt, LedgerState.PUBLISH_UNKNOWN, now, outcome="publish_unknown")
                return finish(ExitCode.PUBLISH_UNKNOWN, "publish_outcome_unknown", original_preserved=True,
                              error_class=_error_class(exc))

            published = True
            await _put(ledger, attempt, LedgerState.PUBLISHED, now)
            try:
                await session.ack(original)
            except Exception as exc:  # noqa: BLE001
                ack_error = _error_class(exc)
    except Exception as exc:  # noqa: BLE001
        if not published:
            # Nothing was published. A ledger record left in `publishing` blocks a
            # later replay until an operator has checked: the safe direction.
            code, outcome = _failure(exc)
            return finish(code, outcome, published=False, error_class=_error_class(exc))
        ack_error = ack_error or _error_class(exc)

    if ack_error is not None:
        await _put(ledger, attempt, LedgerState.ACK_UNCONFIRMED, now, outcome="ack_unconfirmed")
        return finish(ExitCode.ACK_UNCONFIRMED, "published_ack_unconfirmed", published=True,
                      error_class=ack_error, ledger_write_failed=attempt.ledger_write_failed)

    # Verify with a fresh channel: is the original gone, has the copy already come back?
    try:
        async with broker.session() as session:
            rescanned = await scan(session, dlq, max_scan=max_scan, allow_partial=True)
            still = [summarize(m, source_queue=target_queue) for m in rescanned.messages]
    except Exception as exc:  # noqa: BLE001
        await _put(ledger, attempt, LedgerState.ACK_UNCONFIRMED, now, outcome="ack_unverified")
        return finish(ExitCode.ACK_UNCONFIRMED, "published_ack_unverified", published=True,
                      error_class=_error_class(exc), ledger_write_failed=attempt.ledger_write_failed)

    same_id = [s for s in still if s.event_id == event_id]
    original_present = any(s.last_replay_id == original_summary.last_replay_id for s in same_id)
    copy_rejected = any(s.last_replay_id == attempt.replay_id for s in same_id)
    if original_present or not rescanned.complete:
        outcome = "published_ack_unconfirmed" if original_present else "published_ack_unverified"
        await _put(ledger, attempt, LedgerState.ACK_UNCONFIRMED, now, outcome=outcome)
        return finish(ExitCode.ACK_UNCONFIRMED, outcome, published=True,
                      ledger_write_failed=attempt.ledger_write_failed)
    if copy_rejected:
        await _put(ledger, attempt, LedgerState.REJECTED_AFTER_REPLAY, now, outcome="rejected_after_replay")
        return finish(ExitCode.REJECTED_AFTER_REPLAY, "rejected_after_replay", published=True, acknowledged=True,
                      ledger_write_failed=attempt.ledger_write_failed)
    await _put(ledger, attempt, LedgerState.COMPLETED, now, outcome="completed")
    return finish(ExitCode.OK, "replayed", published=True, acknowledged=True,
                  ledger_write_failed=attempt.ledger_write_failed)

