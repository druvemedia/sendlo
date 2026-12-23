"""Unified Notifications Phase 2 (E3): DLQ inspection and single-message replay.

Every test runs against an in-memory broker that models a classic RabbitMQ
queue (`basic.get` without ack holds a message; closing the channel returns
held messages to their original positions; `ack` removes one) and an
in-memory ledger. No RabbitMQ, Redis or database is touched and every
message is synthetic.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import itertools
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import BaseModel, ValidationError

from app.services import notification_dlq_replay as dlq_mod
from app.services.notification_dlq_replay import (
    REPLAY_COUNT_HEADER,
    REPLAY_ID_HEADER,
    REPLAYED_AT_HEADER,
    BrokerError,
    DlqMessage,
    ExitCode,
    LedgerState,
    PublishRejected,
    inspect_dlq,
    replay_one,
    replay_status,
    summarize,
)
from app.workers import notification_dlq_tool as tool
from app.workers.notification_event_consumer import ROUTING_KEYS, SESSION_ENDING_SECURITY_ACTIONS
from sendlo_shared.event_bus import EVENT_REGISTRY, EventConsumer

SOURCE = "notification_events"
DLQ = "notification_events.dlq"

# Synthetic personal data: none of these strings may ever appear in output or logs.
SECRET_EMAIL = "synthetic.person@example.invalid"
SECRET_PHONE = "+919999900000"
SECRET_USER = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
SECRET_TOKEN = "tok_SYNTHETIC_secret_value"
FORBIDDEN = (SECRET_EMAIL, SECRET_PHONE, SECRET_USER, SECRET_TOKEN, "synthetic.person", "example.invalid")

DEAD_AT = datetime(2026, 12, 21, 15, 26, 31, tzinfo=UTC)


# ---------------------------------------------------------------- fakes


@dataclass
class Stored:
    seq: int
    body: bytes
    headers: dict
    content_type: str | None
    correlation_id: str | None
    redelivered: bool = False


@dataclass
class FakeBroker:
    """Classic-queue semantics, plus switches to inject each failure mode."""

    queues: dict[str, list[Stored]] = field(default_factory=lambda: {SOURCE: [], DLQ: []})
    ops: list[tuple] = field(default_factory=list)
    publish_mode: str = "ok"  # ok | reject | unknown | enqueue_then_unknown
    ack_mode: str = "ok"  # ok | raise | lost
    open_fails: bool = False
    fail_open_after: int | None = None  # sessions allowed before opening fails
    on_publish: Any = None  # hook(broker, stored) e.g. consumer rejects the copy again
    on_get: Any = None  # async hook(broker), run before each basic.get
    # Session numbers (1-based) whose connection dies before the closing round-trip:
    # their held messages stay invisible ("limbo") until `broker_notices_dead_connections`.
    unclean_sessions: set[int] = field(default_factory=set)
    limbo: list[tuple[str, Stored]] = field(default_factory=list)
    sessions_opened: int = 0
    _seq: itertools.count = field(default_factory=lambda: itertools.count(1))

    def add(self, queue: str, body: bytes, headers: dict | None = None, correlation_id: str | None = "corr-1",
            content_type: str | None = "application/json") -> Stored:
        stored = Stored(next(self._seq), body, dict(headers or {}), content_type, correlation_id)
        self.queues[queue].append(stored)
        return stored

    def snapshot(self, queue: str) -> list[tuple]:
        return [(m.seq, m.body, json.dumps(m.headers, default=str, sort_keys=True), m.content_type,
                 m.correlation_id) for m in self.queues[queue]]

    @contextlib.asynccontextmanager
    async def session(self):
        if self.open_fails or (self.fail_open_after is not None and self.sessions_opened >= self.fail_open_after):
            raise ConnectionError("amqp://user:SYNTHETIC_PASSWORD@broker/ refused")
        self.sessions_opened += 1
        number = self.sessions_opened
        s = FakeSession(self)
        try:
            yield s
        finally:
            if number in self.unclean_sessions:
                s.closed_cleanly = False
                self.limbo.extend(s.held.values())
                s.held.clear()
            else:
                s.closed_cleanly = True
                s.close()

    def broker_notices_dead_connections(self) -> None:
        for queue, stored in self.limbo:
            stored.redelivered = True
            self.queues[queue].append(stored)
            self.queues[queue].sort(key=lambda m: m.seq)
        self.limbo.clear()


class FakeSession:
    def __init__(self, broker: FakeBroker) -> None:
        self.b = broker
        self.held: dict[int, tuple[str, Stored]] = {}
        self.closed_cleanly: bool | None = None

    async def ready_count(self, queue: str) -> int:
        self.b.ops.append(("declare_passive", queue))
        if queue not in self.b.queues:
            raise BrokerError("NOT_FOUND")
        return len(self.b.queues[queue])

    async def get(self, queue: str) -> DlqMessage | None:
        self.b.ops.append(("get", queue))
        if self.b.on_get is not None:
            await self.b.on_get(self.b)
        if not self.b.queues[queue]:
            return None
        stored = self.b.queues[queue].pop(0)
        self.held[stored.seq] = (queue, stored)
        return DlqMessage(stored.body, dict(stored.headers), stored.content_type, stored.correlation_id,
                          handle=stored.seq)

    async def publish_to_queue(self, queue, *, body, content_type, correlation_id, headers) -> None:
        self.b.ops.append(("publish", queue))
        if self.b.publish_mode == "reject":
            raise PublishRejected("DeliveryError")
        if self.b.publish_mode == "unknown":
            raise TimeoutError("confirm timed out")
        stored = self.b.add(queue, body, headers, correlation_id, content_type)
        if self.b.on_publish is not None:
            self.b.on_publish(self.b, queue, stored)
        if self.b.publish_mode == "enqueue_then_unknown":
            raise ConnectionError("connection reset")
        if self.b.publish_mode == "enqueue_then_hang":
            await asyncio.Event().wait()  # the confirm never comes: only a cancellation ends this

    async def ack(self, message: DlqMessage) -> None:
        self.b.ops.append(("ack", message.handle))
        if self.b.ack_mode == "raise":
            raise RuntimeError("ChannelInvalidStateError")
        if self.b.ack_mode == "interrupt":
            raise asyncio.CancelledError
        if self.b.ack_mode == "lost":
            return  # the broker never applies it: the message comes back on close
        self.held.pop(message.handle)

    def close(self) -> None:
        for queue, stored in self.held.values():
            stored.redelivered = True
            self.b.queues[queue].append(stored)
            self.b.queues[queue].sort(key=lambda m: m.seq)
        self.held.clear()


@dataclass
class FakeLedger:
    records: dict[str, dict] = field(default_factory=dict)
    lock: str | None = None
    down: bool = False
    put_fails_from_state: str | None = None
    fail_puts_after: int | None = None  # puts allowed before every later put fails
    puts: int = 0
    lock_attempts: int = 0

    async def acquire_lock(self, token: str, ttl_seconds: int) -> bool:
        self.lock_attempts += 1
        if self.down:
            raise ConnectionError("redis://:SYNTHETIC_PASSWORD@redis down")
        if self.lock is not None:
            return False
        self.lock = token
        return True

    async def release_lock(self, token: str) -> None:
        if self.lock == token:
            self.lock = None

    async def get(self, event_id: str) -> dict | None:
        if self.down:
            raise ConnectionError("down")
        return json.loads(json.dumps(self.records[event_id])) if event_id in self.records else None

    async def put(self, event_id: str, record: dict) -> None:
        self.puts += 1
        if self.down or (self.put_fails_from_state and record["state"] == self.put_fails_from_state):
            raise ConnectionError("down")
        if self.fail_puts_after is not None and self.puts > self.fail_puts_after:
            raise ConnectionError("down")
        self.records[event_id] = json.loads(json.dumps(record))


# ---------------------------------------------------------------- helpers


def death(count: int = 1, reason: str = "rejected") -> dict:
    return {"x-death": [{"count": count, "reason": reason, "queue": SOURCE, "time": DEAD_AT,
                         "exchange": "sendlo.events", "routing-keys": ["x"]}],
            "x-first-death-queue": SOURCE, "x-first-death-reason": reason}


def body(event_name: str = "payment.failed", **fields) -> tuple[str, bytes]:
    event_id = fields.pop("event_id", str(uuid.uuid4()))
    payload = {"event_id": event_id, "event_name": event_name, "event_version": 1,
               "correlation_id": "corr-1", "occurred_at": "2026-12-21T15:26:30+00:00", **fields}
    return event_id, json.dumps(payload).encode()


def valid_registered(**extra) -> tuple[str, bytes]:
    return body("user.registered", user_id=SECRET_USER, email=SECRET_EMAIL, phone=SECRET_PHONE, **extra)


def valid_security(action: str = "SESSIONS_REVOKED") -> tuple[str, bytes]:
    return body("auth.security_event", user_id=SECRET_USER, action=action)


async def do_replay(broker, ledger, event_id, **kw):
    kw.setdefault("operator", "ops.alex")
    return await replay_one(
        broker, ledger, dlq=DLQ, target_queue=SOURCE, event_id=event_id,
        replayable_event_names=ROUTING_KEYS, session_ending_actions=SESSION_ENDING_SECURITY_ACTIONS, **kw,
    )


def assert_no_secrets(*texts: str) -> None:
    for text in texts:
        for secret in FORBIDDEN + ("SYNTHETIC_PASSWORD", "refused", "timed out"):
            assert secret not in text, secret


def three_message_dlq() -> tuple[FakeBroker, list[str]]:
    broker = FakeBroker()
    ids = []
    for _ in range(3):
        event_id, raw = valid_registered()
        broker.add(DLQ, raw, death())
        ids.append(event_id)
    return broker, ids


# ---------------------------------------------------------------- inspection


@pytest.mark.asyncio
async def test_inspection_does_not_mutate_the_dlq():
    broker, _ = three_message_dlq()
    broker.add(SOURCE, b'{"other": true}')
    before_dlq, before_src = broker.snapshot(DLQ), broker.snapshot(SOURCE)

    code, result = await inspect_dlq(broker, FakeLedger(), dlq=DLQ, source_queue=SOURCE)

    assert code == ExitCode.OK and result["scanned"] == 3 and result["scan_complete"] is True
    assert broker.snapshot(DLQ) == before_dlq  # same messages, bodies, headers and order
    assert broker.snapshot(SOURCE) == before_src
    assert {op[0] for op in broker.ops} <= {"declare_passive", "get"}  # no ack, no publish


@pytest.mark.asyncio
async def test_inspection_never_outputs_payload_or_personal_data(caplog):
    broker = FakeBroker()
    _, raw = valid_registered(token=SECRET_TOKEN)
    broker.add(DLQ, raw, death())
    _, bad = body("user.registered", user_id=SECRET_USER, email=12345, phone=SECRET_PHONE)
    broker.add(DLQ, bad, death())
    broker.add(DLQ, json.dumps({"event_name": SECRET_EMAIL, "event_id": SECRET_TOKEN}).encode(), death())
    broker.add(DLQ, b"not json " + SECRET_EMAIL.encode(), death())

    with caplog.at_level(logging.DEBUG):
        code, result = await inspect_dlq(broker, FakeLedger(), dlq=DLQ, source_queue=SOURCE)

    assert code == ExitCode.OK
    out = json.dumps(result)
    assert_no_secrets(out, caplog.text)
    assert "12345" not in out
    assert set(result["messages"][0]) == {
        "position", "event_id", "event_id_status", "event_name", "occurred_at", "first_dead_lettered_at",
        "death_count", "death_reason", "dead_lettered_from", "replay_count", "last_replay_id", "schema_status",
        "schema_errors", "failure_category", "exception_class", "side_effects", "copies_in_dlq",
    }


@pytest.mark.asyncio
async def test_inspection_fields_for_the_known_incident_shape():
    """The production incident: a `user.registered` whose `email` failed `string_type`."""
    broker = FakeBroker()
    event_id, raw = body("user.registered", user_id=SECRET_USER, email=12345)
    broker.add(DLQ, raw, death())

    _, result = await inspect_dlq(broker, FakeLedger(), dlq=DLQ, source_queue=SOURCE)
    msg = result["messages"][0]

    assert msg["event_id"] == event_id and msg["event_id_status"] == "ok"
    assert msg["event_name"] == "user.registered"
    assert msg["occurred_at"] == "2026-12-21T15:26:30+00:00"
    assert msg["first_dead_lettered_at"] == DEAD_AT.isoformat()
    assert (msg["death_count"], msg["death_reason"], msg["dead_lettered_from"]) == (1, "rejected", SOURCE)
    assert msg["schema_status"] == "invalid"
    assert msg["schema_errors"] == [{"type": "string_type", "loc": ["email"]}]
    assert msg["failure_category"] == "validation_error"
    assert msg["exception_class"] is None
    assert msg["replay_count"] == 0 and msg["copies_in_dlq"] == 1


@pytest.mark.asyncio
async def test_inspection_reports_unusable_messages_without_echoing_them():
    broker = FakeBroker()
    broker.add(DLQ, b"\xff\xfe not json", death())
    broker.add(DLQ, json.dumps({"event_name": "nope.secret_name", "event_id": "not-a-uuid"}).encode(), {})

    _, result = await inspect_dlq(broker, FakeLedger(), dlq=DLQ, source_queue=SOURCE)
    first, second = result["messages"]

    assert (first["schema_status"], first["failure_category"], first["event_id"]) == (
        "malformed_body", "malformed_body", None)
    assert (second["event_name"], second["event_id"], second["event_id_status"]) == (
        "<unrecognised>", None, "malformed")
    assert second["failure_category"] == "unknown_event"
    assert "secret_name" not in json.dumps(result) and "not-a-uuid" not in json.dumps(result)


def test_schema_error_locations_never_echo_payload_keys():
    class Model(BaseModel):
        labels: dict[str, int]

    with pytest.raises(ValidationError) as caught:
        Model.model_validate({"labels": {SECRET_EMAIL: "x"}})
    errors = dlq_mod._safe_schema_errors(Model, caught.value)
    assert errors == ({"type": "int_parsing", "loc": ["labels", "*"]},)


@pytest.mark.asyncio
async def test_inspection_is_paginated_and_bounded():
    broker = FakeBroker()
    for _ in range(7):
        broker.add(DLQ, valid_registered()[1], death())

    _, page = await inspect_dlq(broker, FakeLedger(), dlq=DLQ, source_queue=SOURCE, limit=3, offset=3)
    assert [m["position"] for m in page["messages"]] == [4, 5, 6]
    assert page["next_offset"] == 6 and page["returned"] == 3

    _, partial = await inspect_dlq(broker, FakeLedger(), dlq=DLQ, source_queue=SOURCE, max_scan=5)
    assert partial["scanned"] == 5 and partial["scan_complete"] is False and partial["ready_count"] == 7
    assert len(broker.queues[DLQ]) == 7


@pytest.mark.asyncio
async def test_inspection_flags_side_effects_and_duplicates():
    broker = FakeBroker()
    event_id, raw = valid_security()
    broker.add(DLQ, raw, death())
    broker.add(DLQ, raw, death())

    _, result = await inspect_dlq(broker, FakeLedger(), dlq=DLQ, source_queue=SOURCE,
                                  session_ending_actions=SESSION_ENDING_SECURITY_ACTIONS)
    assert result["duplicate_event_ids"] == 1
    assert result["messages"][0]["copies_in_dlq"] == 2
    assert result["messages"][0]["side_effects"] == ["invalidates_all_device_tokens"]
    assert result["messages"][0]["failure_category"] == "handler_error"


@pytest.mark.asyncio
async def test_inspection_reports_broker_unavailable_by_class_only():
    code, result = await inspect_dlq(FakeBroker(open_fails=True), FakeLedger(), dlq=DLQ, source_queue=SOURCE)
    assert code == ExitCode.UNAVAILABLE and result["error_class"] == "ConnectionError"
    assert_no_secrets(json.dumps(result))


# ---------------------------------------------------------------- replay: selection


@pytest.mark.asyncio
async def test_replays_exactly_one_message_and_leaves_the_others_untouched():
    broker, ids = three_message_dlq()
    others_before = [m for m in broker.snapshot(DLQ) if json.loads(m[1])["event_id"] != ids[1]]
    original = next(m for m in broker.queues[DLQ] if json.loads(m.body)["event_id"] == ids[1])
    ledger = FakeLedger()

    code, result = await do_replay(broker, ledger, ids[1])

    assert code == ExitCode.OK and result["result"] == "replayed"
    assert [op for op in broker.ops if op[0] in {"publish", "ack"}] == [("publish", SOURCE), ("ack", original.seq)]
    assert broker.snapshot(DLQ) == others_before  # same two messages, same order
    assert len(broker.queues[SOURCE]) == 1
    copy = broker.queues[SOURCE][0]
    assert copy.body == original.body  # byte for byte: event_id, occurred_at, payload preserved
    assert (copy.content_type, copy.correlation_id) == ("application/json", "corr-1")
    assert not any(k.startswith("x-") for k in copy.headers)
    assert copy.headers[REPLAY_ID_HEADER] == result["replay_id"]
    assert copy.headers[REPLAY_COUNT_HEADER] == 1 and REPLAYED_AT_HEADER in copy.headers
    assert ledger.lock is None


@pytest.mark.parametrize(("event_id", "outcome"), [
    (None, "missing_event_id"),
    ("", "missing_event_id"),
    ("1234", "malformed_event_id"),
    ("{12345678-1234-1234-1234-123456789abc}", "malformed_event_id"),
    ("123456781234123412341234567890ab", "malformed_event_id"),
])
@pytest.mark.asyncio
async def test_missing_or_malformed_ids_are_rejected_before_anything_is_touched(event_id, outcome):
    broker, _ = three_message_dlq()
    ledger = FakeLedger()
    code, result = await do_replay(broker, ledger, event_id)
    assert (code, result["result"]) == (ExitCode.USAGE, outcome)
    assert broker.sessions_opened == 0 and ledger.lock_attempts == 0


@pytest.mark.asyncio
async def test_unknown_id_is_rejected_and_nothing_changes():
    broker, _ = three_message_dlq()
    before = broker.snapshot(DLQ)
    code, result = await do_replay(broker, FakeLedger(), str(uuid.uuid4()))
    assert (code, result["result"]) == (ExitCode.UNKNOWN_ID, "unknown_event_id")
    assert broker.snapshot(DLQ) == before and not broker.queues[SOURCE]
    assert not [op for op in broker.ops if op[0] in {"publish", "ack"}]


@pytest.mark.asyncio
async def test_ambiguous_id_is_rejected_and_nothing_changes():
    broker = FakeBroker()
    event_id, raw = valid_registered()
    broker.add(DLQ, raw, death())
    broker.add(DLQ, raw, death())
    before = broker.snapshot(DLQ)

    code, result = await do_replay(broker, FakeLedger(), event_id.upper())  # case-insensitive match

    assert (code, result["result"], result["copies_in_dlq"]) == (ExitCode.AMBIGUOUS_ID, "ambiguous_event_id", 2)
    assert broker.snapshot(DLQ) == before and not broker.queues[SOURCE]


@pytest.mark.asyncio
async def test_refuses_when_the_dlq_is_larger_than_the_scan_bound():
    broker, ids = three_message_dlq()
    code, result = await do_replay(broker, FakeLedger(), ids[0], max_scan=2)
    assert (code, result["result"]) == (ExitCode.REFUSED, "dlq_larger_than_max_scan")
    assert not [op for op in broker.ops if op[0] in {"get", "publish", "ack"}]


@pytest.mark.asyncio
async def test_schema_invalid_message_is_not_replayed():
    broker = FakeBroker()
    event_id, raw = body("user.registered", user_id=SECRET_USER, email=12345)
    broker.add(DLQ, raw, death())
    before = broker.snapshot(DLQ)

    code, result = await do_replay(broker, FakeLedger(), event_id)

    assert (code, result["result"]) == (ExitCode.REFUSED, "schema_invalid")
    assert result["schema_errors"] == [{"type": "string_type", "loc": ["email"]}]
    assert broker.snapshot(DLQ) == before and not broker.queues[SOURCE]


@pytest.mark.asyncio
async def test_event_not_bound_to_the_queue_is_not_replayed():
    broker = FakeBroker()
    event_id, raw = body("user.logged_in", user_id=SECRET_USER, session_id="s")
    broker.add(DLQ, raw, death())
    code, result = await do_replay(broker, FakeLedger(), event_id)
    assert (code, result["result"]) == (ExitCode.REFUSED, "event_not_bound_to_target_queue")
    assert not broker.queues[SOURCE]


@pytest.mark.asyncio
async def test_session_ending_security_event_needs_explicit_confirmation():
    broker = FakeBroker()
    event_id, raw = valid_security("SESSIONS_REVOKED")
    broker.add(DLQ, raw, death())

    code, result = await do_replay(broker, FakeLedger(), event_id)
    assert (code, result["result"]) == (ExitCode.REFUSED, "side_effect_confirmation_required")
    assert not broker.queues[SOURCE] and len(broker.queues[DLQ]) == 1

    code, _ = await do_replay(broker, FakeLedger(), event_id, confirm_device_token_invalidation=True)
    assert code == ExitCode.OK and len(broker.queues[SOURCE]) == 1 and not broker.queues[DLQ]


# ---------------------------------------------------------------- replay: failure modes


@pytest.mark.asyncio
async def test_publish_failure_preserves_the_original_and_is_not_retried():
    broker, ids = three_message_dlq()
    before = broker.snapshot(DLQ)
    broker.publish_mode = "reject"
    ledger = FakeLedger()

    code, result = await do_replay(broker, ledger, ids[0])

    assert (code, result["result"], result["original_preserved"]) == (ExitCode.PUBLISH_FAILED, "publish_failed", True)
    assert [op[0] for op in broker.ops].count("publish") == 1  # no automatic retry
    assert not [op for op in broker.ops if op[0] == "ack"]
    assert broker.snapshot(DLQ) == before and not broker.queues[SOURCE]
    assert ledger.records[ids[0]]["state"] == LedgerState.PUBLISH_FAILED

    # Nothing was published, so a later, manual attempt is allowed.
    broker.publish_mode = "ok"
    code, _ = await do_replay(broker, ledger, ids[0])
    assert code == ExitCode.OK and len(broker.queues[SOURCE]) == 1


@pytest.mark.parametrize("mode", ["unknown", "enqueue_then_unknown"])
@pytest.mark.asyncio
async def test_unknown_publish_outcome_keeps_the_original_and_blocks_a_second_attempt(mode):
    broker, ids = three_message_dlq()
    before = broker.snapshot(DLQ)
    broker.publish_mode = mode
    ledger = FakeLedger()

    code, result = await do_replay(broker, ledger, ids[0])

    assert (code, result["result"]) == (ExitCode.PUBLISH_UNKNOWN, "publish_outcome_unknown")
    assert broker.snapshot(DLQ) == before  # original not acknowledged
    assert ledger.records[ids[0]]["state"] == LedgerState.PUBLISH_UNKNOWN

    broker.publish_mode = "ok"
    code, result = await do_replay(broker, ledger, ids[0])
    assert (code, result["result"]) == (ExitCode.REFUSED, "previous_replay_unresolved")
    assert len(broker.queues[SOURCE]) == (1 if mode == "enqueue_then_unknown" else 0)


@pytest.mark.parametrize("mode", ["raise", "lost"])
@pytest.mark.asyncio
async def test_ack_failure_never_loses_the_original_and_blocks_a_second_replay(mode):
    broker, ids = three_message_dlq()
    before = broker.snapshot(DLQ)
    broker.ack_mode = mode
    ledger = FakeLedger()

    code, result = await do_replay(broker, ledger, ids[0])

    assert code == ExitCode.ACK_UNCONFIRMED and result["published"] is True
    assert result["result"] == "published_ack_unconfirmed"
    assert broker.snapshot(DLQ) == before  # the original is back in the DLQ, unchanged
    assert len(broker.queues[SOURCE]) == 1  # one copy: the documented duplicate risk
    assert ledger.records[ids[0]]["state"] == LedgerState.ACK_UNCONFIRMED

    broker.ack_mode = "ok"
    code, result = await do_replay(broker, ledger, ids[0])
    assert (code, result["result"]) == (ExitCode.REFUSED, "previous_replay_unresolved")
    assert len(broker.queues[SOURCE]) == 1


@pytest.mark.asyncio
async def test_broker_lost_before_verification_reports_unverified():
    broker, ids = three_message_dlq()
    broker.fail_open_after = 1  # the replay session works, the verification session cannot open
    ledger = FakeLedger()
    code, result = await do_replay(broker, ledger, ids[0])
    assert (code, result["result"]) == (ExitCode.ACK_UNCONFIRMED, "published_ack_unverified")
    assert ledger.records[ids[0]]["state"] == LedgerState.ACK_UNCONFIRMED
    assert_no_secrets(json.dumps(result))


@pytest.mark.asyncio
async def test_broker_unavailable_before_publishing_changes_nothing():
    broker, ids = three_message_dlq()
    broker.open_fails = True
    ledger = FakeLedger()
    code, result = await do_replay(broker, ledger, ids[0])
    assert (code, result["result"], result["published"]) == (ExitCode.UNAVAILABLE, "broker_unavailable", False)
    assert ledger.records == {} and ledger.lock is None
    assert_no_secrets(json.dumps(result))


@pytest.mark.asyncio
async def test_ledger_unavailable_fails_closed_without_touching_the_broker():
    broker, ids = three_message_dlq()
    code, result = await do_replay(broker, FakeLedger(down=True), ids[0])
    assert (code, result["result"]) == (ExitCode.UNAVAILABLE, "ledger_unavailable")
    assert broker.sessions_opened == 0
    assert_no_secrets(json.dumps(result))


@pytest.mark.asyncio
async def test_ledger_write_failure_before_publish_publishes_nothing():
    broker, ids = three_message_dlq()
    before = broker.snapshot(DLQ)
    code, result = await do_replay(broker, FakeLedger(put_fails_from_state=LedgerState.PUBLISHING), ids[0])
    assert (code, result["result"], result["published"]) == (ExitCode.UNAVAILABLE, "ledger_unavailable", False)
    assert broker.snapshot(DLQ) == before and not broker.queues[SOURCE]


@pytest.mark.asyncio
async def test_concurrent_operation_is_refused_by_the_lock():
    broker, ids = three_message_dlq()
    code, result = await do_replay(broker, FakeLedger(lock="someone-else"), ids[0])
    assert (code, result["result"]) == (ExitCode.REFUSED, "another_dlq_operation_in_progress")
    assert broker.sessions_opened == 0


# ---------------------------------------------------------------- duplicates and audit


@pytest.mark.asyncio
async def test_a_completed_replay_cannot_be_replayed_again():
    broker, ids = three_message_dlq()
    ledger = FakeLedger()
    assert (await do_replay(broker, ledger, ids[0]))[0] == ExitCode.OK

    code, result = await do_replay(broker, ledger, ids[0], allow_repeat=True)
    assert (code, result["result"], result["previous_state"]) == (
        ExitCode.UNKNOWN_ID, "unknown_event_id", LedgerState.COMPLETED)

    # The same event dead-lettered again by some other path (not this tool's copy): still refused.
    broker.add(DLQ, broker.queues[SOURCE][0].body, death())
    code, result = await do_replay(broker, ledger, ids[0], allow_repeat=True)
    assert (code, result["result"], result["repeat_allowed_with_flag"]) == (
        ExitCode.REFUSED, "already_replayed", False)
    assert len(broker.queues[SOURCE]) == 1


def _consumer_rejects_copy(broker: FakeBroker, queue: str, stored: Stored) -> None:
    """The consumer takes the copy and it fails again: RabbitMQ dead-letters it."""
    if queue == SOURCE:
        broker.queues[SOURCE].remove(stored)
        broker.add(DLQ, stored.body, {**stored.headers, **death()}, stored.correlation_id)


@pytest.mark.asyncio
async def test_consumer_rejection_after_replay_and_the_explicit_repeat():
    broker, ids = three_message_dlq()
    broker.on_publish = _consumer_rejects_copy
    ledger = FakeLedger()

    code, first = await do_replay(broker, ledger, ids[0])
    assert (code, first["result"]) == (ExitCode.REJECTED_AFTER_REPLAY, "rejected_after_replay")
    assert ledger.records[ids[0]]["state"] == LedgerState.REJECTED_AFTER_REPLAY

    code, status = await replay_status(broker, ledger, dlq=DLQ, source_queue=SOURCE, event_id=ids[0])
    assert code == ExitCode.OK and status["rejected_after_replay"] is True
    assert status["dlq_copies"] == [{"replay_count": 1, "last_replay_id": first["replay_id"],
                                     "is_latest_replayed_copy": True, "schema_status": "valid",
                                     "first_dead_lettered_at": DEAD_AT.isoformat()}]

    code, result = await do_replay(broker, ledger, ids[0])  # no flag: refused
    assert (code, result["result"], result["repeat_allowed_with_flag"]) == (
        ExitCode.REFUSED, "already_replayed", True)

    broker.on_publish = None
    code, second = await do_replay(broker, ledger, ids[0], allow_repeat=True)
    assert code == ExitCode.OK and second["replay_count"] == 2
    assert broker.queues[SOURCE][0].headers[REPLAY_COUNT_HEADER] == 2
    assert [h["outcome"] for h in ledger.records[ids[0]]["history"]] == ["rejected_after_replay", "completed"]
    assert len(broker.queues[DLQ]) == 2


@pytest.mark.asyncio
async def test_successful_replay_writes_a_safe_audit_record(caplog):
    broker = FakeBroker()
    event_id, raw = valid_registered(token=SECRET_TOKEN)
    broker.add(DLQ, raw, death())
    ledger = FakeLedger()
    fixed = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)

    with caplog.at_level(logging.INFO, logger="notification-service.notification_dlq_replay"):
        code, result = await do_replay(broker, ledger, event_id, operator="ops.alex", now=lambda: fixed,
                                       new_replay_id=lambda: "11111111-2222-3333-4444-555555555555")

    assert code == ExitCode.OK
    record = ledger.records[event_id]
    assert record["state"] == LedgerState.COMPLETED
    assert record["history"] == [{"at": fixed.isoformat(), "replay_id": "11111111-2222-3333-4444-555555555555",
                                  "operator": "ops.alex", "outcome": "completed"}]
    audit = [r for r in caplog.records if r.getMessage() == "notification_dlq.replay"]
    assert len(audit) == 1
    assert (audit[0].audit_action, audit[0].event_id, audit[0].operator, audit[0].outcome) == (
        "notification_dlq.replay", event_id, "ops.alex", "replayed")
    assert audit[0].event_name == "user.registered" and audit[0].created
    assert_no_secrets(json.dumps(result), json.dumps(record), caplog.text,
                      json.dumps([vars(r) for r in audit], default=str))


@pytest.mark.parametrize("operator", [None, "", "alex@example.com", "a b", "x" * 65, "-lead"])
@pytest.mark.asyncio
async def test_operator_handle_is_required_and_cannot_be_an_email(operator):
    broker, ids = three_message_dlq()
    code, result = await do_replay(broker, FakeLedger(), ids[0], operator=operator)
    assert (code, result["result"]) == (ExitCode.USAGE, "invalid_operator")
    assert broker.sessions_opened == 0


@pytest.mark.asyncio
async def test_status_is_read_only():
    broker, ids = three_message_dlq()
    before = broker.snapshot(DLQ)
    ledger = FakeLedger()
    code, result = await replay_status(broker, ledger, dlq=DLQ, source_queue=SOURCE, event_id=ids[2])
    assert code == ExitCode.OK and result["ledger"] is None and len(result["dlq_copies"]) == 1
    assert broker.snapshot(DLQ) == before and ledger.records == {}
    assert (ledger.lock_attempts, ledger.lock) == (1, None)  # its own lock, released again
    code, _ = await replay_status(broker, ledger, dlq=DLQ, source_queue=SOURCE, event_id=str(uuid.uuid4()))
    assert code == ExitCode.UNKNOWN_ID


# ---------------------------------------------------------------- consumer semantics preserved


@pytest.mark.asyncio
async def test_replayed_copy_goes_through_the_unchanged_consumer_validation():
    """The copy is dispatched by the same `EventConsumer` path: same class, same event_id."""
    broker, ids = three_message_dlq()
    await do_replay(broker, FakeLedger(), ids[1])
    copy = broker.queues[SOURCE][0]

    client = MagicMock()
    client.consume = AsyncMock()
    received = []

    async def handler(event):
        received.append(event)

    await EventConsumer(client, redis_client=None).consume(queue_name=SOURCE, routing_keys=ROUTING_KEYS,
                                                           handler=handler)
    dispatch = client.consume.await_args.kwargs["handler"]
    await dispatch(json.loads(copy.body), copy.correlation_id)

    assert len(received) == 1
    assert isinstance(received[0], EVENT_REGISTRY["user.registered"])
    assert received[0].event_id == ids[1]
    assert received[0].occurred_at == datetime(2026, 12, 21, 15, 26, 30, tzinfo=UTC)


def test_consumer_idempotency_and_dead_letter_wiring_are_unchanged():
    from app.core.rabbitmq import event_consumer
    from app.workers.notification_event_consumer import DEAD_LETTER_ROUTING_KEY

    assert event_consumer._redis is None  # idempotency stays with the delivery-table unique indexes
    assert DEAD_LETTER_ROUTING_KEY == "notification_events.dead"


def test_summary_of_a_valid_event():
    event_id, raw = valid_registered()
    summary = summarize(DlqMessage(raw, death(count=3), "application/json", None), source_queue=SOURCE)
    assert (summary.event_id, summary.schema_status, summary.death_count) == (event_id, "valid", 3)


# ---------------------------------------------------------------- CLI and adapters


def test_cli_offers_no_purge_or_bulk_command():
    parser = tool.build_parser()
    commands = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    assert set(commands.choices) == {"inspect", "status", "replay"}
    for forbidden in ("purge", "replay-all", "delete", "move"):
        with pytest.raises(SystemExit):
            parser.parse_args([forbidden])
    replay_flags = {s for a in commands.choices["replay"]._actions for s in a.option_strings}
    assert replay_flags == {"-h", "--help", "--event-id", "--operator", "--allow-repeat",
                            "--confirm-device-token-invalidation", "--max-scan"}


@pytest.mark.parametrize("argv", [
    ["replay", "--event-id", "a", "--event-id", "b", "--operator", "x"],
    ["replay", "--event-id", "a"],
    ["inspect", "--limit", "0"],
    ["inspect", "--limit", "101"],
    ["inspect", "--max-scan", "5001"],
    ["status"],
])
def test_cli_rejects_bad_arguments(argv):
    with pytest.raises(SystemExit) as exited:
        tool.build_parser().parse_args(argv)
    assert exited.value.code == 2


@pytest.mark.asyncio
async def test_cli_run_command_uses_the_configured_queues():
    broker, ids = three_message_dlq()
    ledger = FakeLedger()
    args = tool.build_parser().parse_args(["replay", "--event-id", ids[0], "--operator", "ops.alex"])
    code, result = await tool.run_command(args, broker=broker, ledger=ledger)
    assert code == ExitCode.OK and (result["queue"], result["target_queue"]) == (DLQ, SOURCE)

    args = tool.build_parser().parse_args(["inspect", "--limit", "1"])
    code, result = await tool.run_command(args, broker=broker, ledger=ledger)
    assert code == ExitCode.OK and result["returned"] == 1


class _FakeAioMessage:
    def __init__(self):
        self.body = b"{}"
        self.headers = {"x-death": []}
        self.content_type = "application/json"
        self.correlation_id = "c"
        self.ack = AsyncMock()


@pytest.mark.asyncio
async def test_aio_pika_session_uses_passive_declare_get_without_ack_and_confirmed_default_exchange():
    channel = MagicMock()
    queue = MagicMock()
    queue.declaration_result.message_count = 4
    incoming = _FakeAioMessage()
    queue.get = AsyncMock(side_effect=[incoming, None])
    channel.declare_queue = AsyncMock(return_value=queue)
    channel.default_exchange.publish = AsyncMock()
    session = tool._AioPikaSession(channel)

    assert await session.ready_count(DLQ) == 4
    channel.declare_queue.assert_awaited_once_with(DLQ, passive=True)
    held = await session.get(DLQ)
    assert queue.get.await_args.kwargs["no_ack"] is False
    assert await session.get(DLQ) is None

    await session.publish_to_queue(SOURCE, body=b"{}", content_type="application/json", correlation_id="c",
                                   headers={REPLAY_ID_HEADER: "r"})
    kwargs = channel.default_exchange.publish.await_args.kwargs
    assert kwargs["routing_key"] == SOURCE and kwargs["mandatory"] is True
    published = channel.default_exchange.publish.await_args.args[0]
    assert published.delivery_mode == 2 and published.headers[REPLAY_ID_HEADER] == "r"

    await session.ack(held)
    incoming.ack.assert_awaited_once()


@pytest.mark.asyncio
async def test_aio_pika_only_an_unroutable_return_is_a_definite_publish_failure():
    from aio_pika import exceptions

    channel = MagicMock()
    # Built without __init__: these constructors need real Basic.Return / Basic.Nack frames.
    returned = exceptions.PublishError.__new__(exceptions.PublishError)
    channel.default_exchange.publish = AsyncMock(side_effect=returned)
    with pytest.raises(PublishRejected):
        await tool._AioPikaSession(channel).publish_to_queue(
            SOURCE, body=b"{}", content_type=None, correlation_id=None, headers={})

    # basic.nack: RabbitMQ could not say whether the copy was stored. Not a definite failure.
    nacked = exceptions.DeliveryError.__new__(exceptions.DeliveryError)
    channel.default_exchange.publish = AsyncMock(side_effect=nacked)
    with pytest.raises(exceptions.DeliveryError):
        await tool._AioPikaSession(channel).publish_to_queue(
            SOURCE, body=b"{}", content_type=None, correlation_id=None, headers={})

    channel.default_exchange.publish = AsyncMock(side_effect=TimeoutError())
    with pytest.raises(TimeoutError):  # unknown outcome: not reported as a definite failure
        await tool._AioPikaSession(channel).publish_to_queue(
            SOURCE, body=b"{}", content_type=None, correlation_id=None, headers={})


@pytest.mark.asyncio
async def test_aio_pika_broker_session_uses_confirms_and_always_closes(monkeypatch):
    channel = MagicMock()
    channel.is_closed = False
    connection = MagicMock()
    connection.channel = AsyncMock(return_value=channel)
    connection.close = AsyncMock(side_effect=RuntimeError("close failed"))
    connect = AsyncMock(return_value=connection)
    monkeypatch.setattr(tool.aio_pika, "connect", connect)

    with pytest.raises(ValueError):
        async with tool.AioPikaDlqBroker("amqp://synthetic").session() as session:
            raise ValueError
    connection.channel.assert_awaited_once_with(publisher_confirms=True, on_return_raises=True)
    connection.close.assert_awaited_once()
    assert session.closed_cleanly is True  # nothing declared, nothing held: the round-trip has nothing to ask

    async with tool.AioPikaDlqBroker("amqp://synthetic").session():
        pass  # a failed close does not raise
    assert connect.await_count == 2


class _FakeRedis:
    def __init__(self):
        self.data: dict[str, str] = {}
        self.ttl: dict[str, int] = {}

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        self.ttl[key] = ex
        return True

    async def get(self, key):
        return self.data.get(key)

    async def delete(self, key):
        self.data.pop(key, None)

    async def eval(self, script, numkeys, *args):
        # Emulates the compare-and-delete script; the real Redis runs it atomically.
        assert script == tool._RELEASE_LOCK_LUA and numkeys == 1
        key, token = args
        if self.data.get(key) == token:
            del self.data[key]
            return 1
        return 0


@pytest.mark.asyncio
async def test_redis_ledger_lock_and_records():
    redis = _FakeRedis()
    ledger = tool.RedisReplayLedger(redis, dlq=DLQ)
    assert await ledger.acquire_lock("a", 600) is True
    assert await ledger.acquire_lock("b", 600) is False
    await ledger.release_lock("b")  # not the owner: lock stays
    assert redis.data[f"notification:dlq_replay:lock:{DLQ}"] == "a"
    await ledger.release_lock("a")
    assert f"notification:dlq_replay:lock:{DLQ}" not in redis.data

    event_id = str(uuid.uuid4())
    assert await ledger.get(event_id) is None
    await ledger.put(event_id, {"state": "completed"})
    assert await ledger.get(event_id) == {"state": "completed"}
    assert redis.ttl[f"notification:dlq_replay:{DLQ}:{event_id}"] == tool.LEDGER_RECORD_TTL_SECONDS


# ---------------------------------------------------------------- review follow-up: concurrency (L1)


@pytest.mark.parametrize("command", ["inspect", "status"])
@pytest.mark.asyncio
async def test_inspect_and_status_refuse_while_another_operation_holds_the_lock(command):
    broker, ids = three_message_dlq()
    ledger = FakeLedger(lock="token-of-a-running-replay")

    if command == "inspect":
        code, result = await inspect_dlq(broker, ledger, dlq=DLQ, source_queue=SOURCE)
    else:
        code, result = await replay_status(broker, ledger, dlq=DLQ, source_queue=SOURCE, event_id=ids[0])

    assert (code, result["result"]) == (ExitCode.REFUSED, "another_dlq_operation_in_progress")
    assert broker.sessions_opened == 0  # never touches the DLQ the replay is working on
    assert ledger.lock == "token-of-a-running-replay"  # never takes or releases another operation's lock


@pytest.mark.asyncio
async def test_a_replay_cannot_start_while_inspect_holds_messages():
    broker, ids = three_message_dlq()
    before = broker.snapshot(DLQ)
    ledger = FakeLedger()
    attempts = []

    async def replay_during_scan(b):
        if not attempts:
            attempts.append(await do_replay(b, ledger, ids[0]))

    broker.on_get = replay_during_scan
    code, result = await inspect_dlq(broker, ledger, dlq=DLQ, source_queue=SOURCE)

    assert code == ExitCode.OK and result["lock"] == "held" and result["scanned"] == 3
    assert [(c, r["result"]) for c, r in attempts] == [(ExitCode.REFUSED, "another_dlq_operation_in_progress")]
    assert broker.snapshot(DLQ) == before and not broker.queues[SOURCE]
    assert ledger.lock is None  # inspect released its own lock


@pytest.mark.asyncio
async def test_inspect_does_not_release_a_lock_it_no_longer_owns():
    broker, _ = three_message_dlq()
    ledger = FakeLedger()

    async def lock_expires_and_is_retaken(b):
        ledger.lock = "newer-operator"  # ours expired; another operator now owns the lock

    broker.on_get = lock_expires_and_is_retaken
    code, _ = await inspect_dlq(broker, ledger, dlq=DLQ, source_queue=SOURCE)
    assert code == ExitCode.OK
    assert ledger.lock == "newer-operator"


@pytest.mark.asyncio
async def test_inspect_without_redis_still_lists_but_warns():
    broker, _ = three_message_dlq()
    code, result = await inspect_dlq(broker, FakeLedger(down=True), dlq=DLQ, source_queue=SOURCE)
    assert code == ExitCode.OK and result["lock"] == "unavailable" and result["scanned"] == 3
    assert "may be incomplete" in result["warning"]
    assert_no_secrets(json.dumps(result))


@pytest.mark.asyncio
async def test_status_needs_redis():
    broker, ids = three_message_dlq()
    code, result = await replay_status(broker, FakeLedger(down=True), dlq=DLQ, source_queue=SOURCE,
                                       event_id=ids[0])
    assert (code, result["result"]) == (ExitCode.UNAVAILABLE, "ledger_unavailable")
    assert broker.sessions_opened == 0


# ---------------------------------------------------------------- review follow-up: crash recovery


@pytest.mark.parametrize("state", [LedgerState.PUBLISHING, LedgerState.PUBLISHED, LedgerState.PUBLISH_UNKNOWN,
                                   LedgerState.ACK_UNCONFIRMED])
@pytest.mark.parametrize("allow_repeat", [False, True])
@pytest.mark.asyncio
async def test_an_unresolved_record_left_by_a_crash_blocks_replay(state, allow_repeat):
    broker, ids = three_message_dlq()
    before = broker.snapshot(DLQ)
    ledger = FakeLedger(records={ids[0]: {"state": state, "replay_id": str(uuid.uuid4()), "history": []}})

    code, result = await do_replay(broker, ledger, ids[0], allow_repeat=allow_repeat)

    assert (code, result["result"], result["previous_state"]) == (
        ExitCode.REFUSED, "previous_replay_unresolved", state)
    assert not [op for op in broker.ops if op[0] in {"publish", "ack"}]
    assert broker.snapshot(DLQ) == before and ledger.records[ids[0]]["state"] == state


@pytest.mark.asyncio
async def test_redis_write_failure_after_publication_leaves_a_blocking_record():
    broker, ids = three_message_dlq()
    ledger = FakeLedger(fail_puts_after=1)  # `publishing` is stored; every later write fails

    code, result = await do_replay(broker, ledger, ids[0])

    assert code == ExitCode.OK and result["ledger_write_failed"] is True
    assert len(broker.queues[SOURCE]) == 1 and len(broker.queues[DLQ]) == 2
    assert ledger.records[ids[0]]["state"] == LedgerState.PUBLISHING  # stale, but blocks the safe way


@pytest.mark.asyncio
async def test_redis_write_failure_with_ack_failure_still_blocks_a_second_replay():
    broker, ids = three_message_dlq()
    broker.ack_mode = "raise"
    ledger = FakeLedger(fail_puts_after=1)

    code, result = await do_replay(broker, ledger, ids[0])
    assert code == ExitCode.ACK_UNCONFIRMED and result["ledger_write_failed"] is True
    assert len(broker.queues[DLQ]) == 3  # original kept

    broker.ack_mode = "ok"
    code, result = await do_replay(broker, ledger, ids[0])
    assert (code, result["result"]) == (ExitCode.REFUSED, "previous_replay_unresolved")
    assert len(broker.queues[SOURCE]) == 1


# ---------------------------------------------------------------- review follow-up: queue growth


@pytest.mark.asyncio
async def test_queue_growing_during_the_scan_makes_it_incomplete_and_replay_refuses():
    broker, ids = three_message_dlq()  # 3 ready: within max_scan=4, so the up-front check passes

    async def new_dead_letter_arrives(b):
        b.add(DLQ, valid_registered()[1], death())

    broker.on_get = new_dead_letter_arrives
    code, result = await do_replay(broker, FakeLedger(), ids[0], max_scan=4)

    assert (code, result["result"]) == (ExitCode.REFUSED, "scan_incomplete")
    assert not [op for op in broker.ops if op[0] in {"publish", "ack"}]
    assert [json.loads(m.body)["event_id"] for m in broker.queues[DLQ][:3]] == ids  # untouched, same order

    broker.ops.clear()
    code, listing = await inspect_dlq(broker, FakeLedger(), dlq=DLQ, source_queue=SOURCE, max_scan=4)
    assert code == ExitCode.OK and listing["scan_complete"] is False and listing["scanned"] == 4


# ---------------------------------------------------------------- review follow-up: malformed headers (L3)


MALFORMED_HEADERS = {
    "replay_id_not_utf8": {**death(), REPLAY_ID_HEADER: b"\xff\xfe\xfd"},
    "replay_id_not_a_uuid": {**death(), REPLAY_ID_HEADER: "not-a-uuid"},
    "replay_count_not_int": {**death(), REPLAY_COUNT_HEADER: "3"},
    "x_death_not_a_list": {"x-death": "rejected"},
    "x_death_entry_not_a_dict": {"x-death": ["rejected"]},
    "reason_not_a_string": {"x-death": [{"count": 1, "reason": ["rejected"], "queue": SOURCE, "time": DEAD_AT}]},
    "reason_not_utf8": {"x-death": [{"count": 1, "reason": b"\xff", "queue": SOURCE, "time": DEAD_AT}]},
    "time_not_a_timestamp": {"x-death": [{"count": 1, "reason": "rejected", "queue": SOURCE, "time": "noon"}]},
    "count_not_int": {"x-death": [{"count": "1", "reason": "rejected", "queue": SOURCE, "time": DEAD_AT}]},
}


@pytest.mark.parametrize("case", sorted(MALFORMED_HEADERS))
@pytest.mark.asyncio
async def test_a_malformed_header_marks_only_that_message_unparseable(case):
    broker = FakeBroker()
    good_before, raw_before = valid_registered()
    bad_id, raw_bad = valid_registered(token=SECRET_TOKEN)
    good_after, raw_after = valid_registered()
    broker.add(DLQ, raw_before, death())
    broker.add(DLQ, raw_bad, MALFORMED_HEADERS[case])
    broker.add(DLQ, raw_after, death())

    code, result = await inspect_dlq(broker, FakeLedger(), dlq=DLQ, source_queue=SOURCE)

    assert code == ExitCode.OK and result["scanned"] == 3 and result["unparseable"] == 1
    first, bad, last = result["messages"]
    assert (first["event_id"], first["schema_status"]) == (good_before, "valid")
    assert (last["event_id"], last["schema_status"]) == (good_after, "valid")
    assert (bad["event_id"], bad["schema_status"], bad["failure_category"]) == (bad_id, "unparseable", "unparseable")
    assert bad["last_replay_id"] is None and bad["death_reason"] is None
    assert_no_secrets(json.dumps(result))

    code, refused = await do_replay(broker, FakeLedger(), bad_id)
    assert (code, refused["result"]) == (ExitCode.REFUSED, "schema_unparseable")
    assert not broker.queues[SOURCE]


@pytest.mark.parametrize("headers", [["not", "a", "dict"], "text"])
def test_headers_that_are_not_a_mapping_are_unparseable(headers):
    event_id, raw = valid_registered()
    summary = summarize(DlqMessage(raw, headers, "application/json", None), source_queue=SOURCE)
    assert (summary.event_id, summary.schema_status) == (event_id, "unparseable")


def test_summarize_never_raises_even_for_unexpected_metadata():
    summary = summarize(DlqMessage(None, None, None, None), source_queue=SOURCE)  # type: ignore[arg-type]
    assert summary.schema_status in {"malformed_body", "unparseable"} and summary.event_id is None


class _ToolBug(Exception):
    """An error raised by this tool's own code, not by the broker."""


@pytest.mark.asyncio
async def test_internal_errors_are_not_reported_as_broker_unavailable():
    broker, ids = three_message_dlq()
    before = broker.snapshot(DLQ)

    async def tool_bug(b):
        raise _ToolBug("boom")

    broker.on_get = tool_bug
    code, result = await inspect_dlq(broker, FakeLedger(), dlq=DLQ, source_queue=SOURCE)
    assert (code, result["result"], result["error_class"]) == (ExitCode.INTERNAL_ERROR, "internal_error", "_ToolBug")

    ledger = FakeLedger()
    code, result = await do_replay(broker, ledger, ids[0])
    assert (code, result["result"], result["published"]) == (ExitCode.INTERNAL_ERROR, "internal_error", False)
    assert broker.snapshot(DLQ) == before and not broker.queues[SOURCE] and ledger.lock is None
    assert "boom" not in json.dumps(result)


@pytest.mark.asyncio
async def test_broker_errors_are_still_reported_as_unavailable():
    from aiormq.exceptions import ChannelNotFoundEntity

    assert dlq_mod._is_broker_error(ChannelNotFoundEntity())
    assert dlq_mod._is_broker_error(ConnectionError()) and dlq_mod._is_broker_error(TimeoutError())
    assert not dlq_mod._is_broker_error(ValueError())

    broker, ids = three_message_dlq()

    async def broker_drops(b):
        raise ConnectionError("amqp://u:SYNTHETIC_PASSWORD@host reset")

    broker.on_get = broker_drops
    code, result = await do_replay(broker, FakeLedger(), ids[0])
    assert (code, result["result"]) == (ExitCode.UNAVAILABLE, "broker_unavailable")
    assert_no_secrets(json.dumps(result))


# ---------------------------------------------------------------- review follow-up: broker rejection (L5)


@pytest.mark.asyncio
async def test_a_broker_nack_is_an_unknown_outcome_and_blocks_further_replay():
    from aio_pika.exceptions import DeliveryError

    broker, ids = three_message_dlq()
    before = broker.snapshot(DLQ)
    ledger = FakeLedger()

    async def nack(queue, **kwargs):
        broker.ops.append(("publish", queue))
        raise DeliveryError.__new__(DeliveryError)

    @contextlib.asynccontextmanager
    async def session():
        async with FakeBroker.session(broker) as s:
            s.publish_to_queue = nack
            yield s

    broker.session = session  # type: ignore[method-assign]
    code, result = await do_replay(broker, ledger, ids[0])

    assert (code, result["result"], result["error_class"]) == (
        ExitCode.PUBLISH_UNKNOWN, "publish_outcome_unknown", "DeliveryError")
    assert broker.snapshot(DLQ) == before  # original kept
    assert ledger.records[ids[0]]["state"] == LedgerState.PUBLISH_UNKNOWN

    code, result = await do_replay(broker, ledger, ids[0], allow_repeat=True)
    assert (code, result["result"]) == (ExitCode.REFUSED, "previous_replay_unresolved")


# ---------------------------------------------------------------- review follow-up: atomic lock release (L4)


@pytest.mark.asyncio
async def test_lock_release_never_deletes_a_newer_operators_lock():
    redis = _FakeRedis()
    ledger = tool.RedisReplayLedger(redis, dlq=DLQ)
    key = f"notification:dlq_replay:lock:{DLQ}"

    assert await ledger.acquire_lock("first", 600) is True
    assert redis.ttl[key] == 600
    redis.data.pop(key)  # the first operation's lock expires
    assert await ledger.acquire_lock("second", 600) is True

    await ledger.release_lock("first")  # the late release of the expired operation
    assert redis.data[key] == "second"
    await ledger.release_lock("second")
    assert key not in redis.data


def test_lock_release_is_a_single_compare_and_delete_script():
    script = " ".join(tool._RELEASE_LOCK_LUA.split())
    assert script == ("if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end "
                      "return 0")


# ---------------------------------------------------------------- pre-production hardening: unclean close (M1)


@pytest.mark.parametrize("ack_mode", ["ok", "lost"])
@pytest.mark.asyncio
async def test_an_unclean_close_after_the_ack_is_unverified_and_never_completed(ack_mode):
    broker, ids = three_message_dlq()
    broker.ack_mode = ack_mode  # "lost": the broker never applied the acknowledgement
    broker.unclean_sessions = {1}  # the replay's connection dies before its closing round-trip
    ledger = FakeLedger()

    code, result = await do_replay(broker, ledger, ids[0])

    assert (code, result["result"]) == (ExitCode.ACK_UNCONFIRMED, "published_ack_unverified")
    assert result["published"] is True and result["connection_closed_cleanly"] is False
    assert "acknowledged" not in result
    record = ledger.records[ids[0]]
    assert record["state"] == LedgerState.ACK_UNCONFIRMED
    assert record["history"][-1]["outcome"] == "ack_unverified"
    assert broker.sessions_opened == 1  # no rescan that could miss a message still held by the dead connection
    assert result["lock_kept_until_expiry"] is True and ledger.lock is not None
    assert len(broker.queues[SOURCE]) == 1  # the confirmed copy

    broker.broker_notices_dead_connections()
    if ack_mode == "lost":
        assert [m.seq for m in broker.queues[DLQ]] == [1, 2, 3]  # the original came back
    ledger.lock = None  # the kept lock expires
    broker.unclean_sessions = set()
    code, result = await do_replay(broker, ledger, ids[0])
    if ack_mode == "lost":
        # The original is back next to a copy that was already published: the record blocks a second copy.
        assert (code, result["result"]) == (ExitCode.REFUSED, "previous_replay_unresolved")
    else:
        assert (code, result["result"]) == (ExitCode.UNKNOWN_ID, "unknown_event_id")  # the ack had applied
    assert len(broker.queues[SOURCE]) == 1


@pytest.mark.asyncio
async def test_an_unclean_verification_scan_keeps_the_lock_but_the_result_stands():
    broker, ids = three_message_dlq()
    broker.unclean_sessions = {2}  # the replay itself closed cleanly; the rescan's connection dies at the end
    ledger = FakeLedger()

    code, result = await do_replay(broker, ledger, ids[0])

    assert (code, result["result"]) == (ExitCode.OK, "replayed")
    assert result["lock_kept_until_expiry"] is True and ledger.lock is not None


@pytest.mark.parametrize("command", ["inspect", "status"])
@pytest.mark.asyncio
async def test_inspect_and_status_keep_the_lock_after_an_unclean_close(command):
    broker, ids = three_message_dlq()
    broker.unclean_sessions = {1}
    ledger = FakeLedger()

    if command == "inspect":
        code, result = await inspect_dlq(broker, ledger, dlq=DLQ, source_queue=SOURCE)
    else:
        code, result = await replay_status(broker, ledger, dlq=DLQ, source_queue=SOURCE, event_id=ids[0])

    assert code == ExitCode.OK
    assert result["connection_closed_cleanly"] is False and result["lock_kept_until_expiry"] is True
    assert ledger.lock is not None
    assert not broker.queues[DLQ]  # the three messages are still held by the dead connection

    code, result = await do_replay(broker, ledger, ids[0])  # a replay now would scan an empty-looking queue
    assert (code, result["result"]) == (ExitCode.REFUSED, "another_dlq_operation_in_progress")
    assert not [op for op in broker.ops if op[0] in {"publish", "ack"}]


@pytest.mark.asyncio
async def test_an_unclean_close_after_a_broker_error_keeps_the_lock():
    broker, ids = three_message_dlq()
    broker.unclean_sessions = {1}

    async def connection_drops(b):
        raise ConnectionResetError("reset")

    broker.on_get = connection_drops
    ledger = FakeLedger()
    code, result = await inspect_dlq(broker, ledger, dlq=DLQ, source_queue=SOURCE)
    assert (code, result["result"]) == (ExitCode.UNAVAILABLE, "broker_unavailable")
    assert result["lock_kept_until_expiry"] is True and ledger.lock is not None


@pytest.mark.asyncio
async def test_a_session_that_reports_nothing_counts_as_unclean():
    broker, ids = three_message_dlq()
    ledger = FakeLedger()

    @contextlib.asynccontextmanager
    async def silent_session():
        async with FakeBroker.session(broker) as s:
            yield s
        del s.closed_cleanly  # an adapter that never says whether it closed cleanly

    broker.session = silent_session
    code, result = await do_replay(broker, ledger, ids[0])
    assert (code, result["result"]) == (ExitCode.ACK_UNCONFIRMED, "published_ack_unverified")
    assert ledger.lock is not None


def _settle_channel(*, closed=False, declare=None):
    channel = MagicMock()
    channel.is_closed = closed
    channel.declare_queue = declare or AsyncMock(return_value=MagicMock())
    return channel


@pytest.mark.asyncio
async def test_aio_pika_settle_is_a_passive_round_trip_on_every_queue_the_session_used():
    channel = _settle_channel()
    session = tool._AioPikaSession(channel, MagicMock())
    session._queues = {SOURCE: MagicMock(), DLQ: MagicMock()}
    assert await session.settle() is True
    assert [c.args for c in channel.declare_queue.await_args_list] == [(SOURCE,), (DLQ,)]
    assert all(c.kwargs == {"passive": True} for c in channel.declare_queue.await_args_list)


@pytest.mark.parametrize("failure", [ConnectionResetError("reset"), RuntimeError("ChannelInvalidStateError")])
@pytest.mark.asyncio
async def test_aio_pika_settle_without_an_answer_is_not_clean(failure):
    channel = _settle_channel(declare=AsyncMock(side_effect=failure))
    session = tool._AioPikaSession(channel, MagicMock())
    session._queues = {DLQ: MagicMock()}
    assert await session.settle() is False


@pytest.mark.asyncio
async def test_aio_pika_settle_times_out(monkeypatch):
    async def never_answers(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(tool, "SETTLE_TIMEOUT_SECONDS", 0.05)
    session = tool._AioPikaSession(_settle_channel(declare=never_answers), MagicMock())
    session._queues = {DLQ: MagicMock()}
    assert await session.settle() is False


@pytest.mark.asyncio
async def test_aio_pika_settle_after_the_broker_closed_the_channel_probes_the_connection():
    connection = MagicMock()
    probe = MagicMock()
    probe.close = AsyncMock()
    connection.channel = AsyncMock(return_value=probe)
    session = tool._AioPikaSession(_settle_channel(closed=True), connection)
    session._queues = {DLQ: MagicMock()}
    assert await session.settle() is True  # connection alive: the broker closed the channel and returned its messages
    probe.close.assert_awaited_once()

    connection.channel = AsyncMock(side_effect=ConnectionResetError("reset"))
    assert await session.settle() is False  # the connection itself is gone
    assert await tool._AioPikaSession(_settle_channel(closed=True)).settle() is False


@pytest.mark.asyncio
async def test_aio_pika_broker_session_reports_an_unclean_close_and_still_closes(monkeypatch):
    channel = _settle_channel(declare=AsyncMock(side_effect=[MagicMock(), ConnectionResetError("reset")]))
    connection = MagicMock()
    connection.channel = AsyncMock(return_value=channel)
    connection.close = AsyncMock()
    monkeypatch.setattr(tool.aio_pika, "connect", AsyncMock(return_value=connection))

    async with tool.AioPikaDlqBroker("amqp://synthetic").session() as session:
        await session.ready_count(DLQ)  # declared: the closing round-trip will ask about it
    assert session.closed_cleanly is False
    connection.close.assert_awaited_once()


# ---------------------------------------------------------------- pre-production hardening: strict ids (L1)

_SLOPPY_IDS = ["{id}\n", "{id}\r\n", " {id}", "{id} ", "\t{id}", "{id}\x00"]


@pytest.mark.parametrize("template", _SLOPPY_IDS)
def test_an_event_id_with_surrounding_characters_is_not_a_uuid(template):
    event_id = str(uuid.uuid4())
    assert dlq_mod.normalize_event_id(template.format(id=event_id)) is None
    assert dlq_mod.normalize_event_id(event_id.upper()) == event_id  # case still normalised


@pytest.mark.parametrize("template", _SLOPPY_IDS)
@pytest.mark.asyncio
async def test_replay_and_status_refuse_a_sloppy_event_id_without_touching_anything(template):
    broker, ids = three_message_dlq()
    ledger = FakeLedger()
    sloppy = template.format(id=ids[0])

    code, result = await do_replay(broker, ledger, sloppy)
    assert (code, result["result"]) == (ExitCode.USAGE, "malformed_event_id")
    code, result = await replay_status(broker, ledger, dlq=DLQ, source_queue=SOURCE, event_id=sloppy)
    assert (code, result["result"]) == (ExitCode.USAGE, "malformed_event_id")
    assert (broker.sessions_opened, ledger.lock_attempts, ledger.records) == (0, 0, {})


@pytest.mark.parametrize("template", _SLOPPY_IDS)
def test_a_body_with_a_sloppy_event_id_is_listed_with_its_event_name(template):
    _, raw = valid_registered(event_id=template.format(id=str(uuid.uuid4())))
    summary = summarize(DlqMessage(raw, death(), "application/json", "c"), source_queue=SOURCE)
    assert (summary.event_id, summary.event_id_status) == (None, "malformed")
    assert summary.event_name == "user.registered" and summary.death_count == 1


@pytest.mark.asyncio
async def test_a_sloppy_replay_id_header_makes_only_that_message_unparseable():
    broker, ids = three_message_dlq()
    broker.queues[DLQ][1].headers[REPLAY_ID_HEADER] = f"{uuid.uuid4()}\n"
    code, result = await inspect_dlq(broker, FakeLedger(), dlq=DLQ, source_queue=SOURCE)
    assert code == ExitCode.OK and result["unparseable"] == 1
    assert [m["schema_status"] for m in result["messages"]] == ["valid", "unparseable", "valid"]


@pytest.mark.parametrize("operator", ["ops.alex\n", "ops.alex\r\n", " ops.alex", "ops.alex "])
@pytest.mark.asyncio
async def test_an_operator_handle_with_surrounding_characters_is_refused(operator):
    broker, ids = three_message_dlq()
    code, result = await do_replay(broker, FakeLedger(), ids[0], operator=operator)
    assert (code, result["result"]) == (ExitCode.USAGE, "invalid_operator")
    assert broker.sessions_opened == 0


# ---------------------------------------------------------------- pre-production hardening: status (L3)


def _dlq_of(count: int) -> tuple[FakeBroker, list[str]]:
    broker = FakeBroker()
    ids = []
    for _ in range(count):
        event_id, raw = valid_registered()
        broker.add(DLQ, raw, death())
        ids.append(event_id)
    return broker, ids


@pytest.mark.asyncio
async def test_status_never_calls_an_id_unknown_after_an_incomplete_scan():
    broker, ids = _dlq_of(5)
    before = broker.snapshot(DLQ)
    ledger = FakeLedger()

    code, result = await replay_status(broker, ledger, dlq=DLQ, source_queue=SOURCE, event_id=ids[4], max_scan=3)

    assert (code, result["result"]) == (ExitCode.REFUSED, "scan_incomplete")
    assert (result["scan_complete"], result["ready_count"], result["dlq_copies"]) == (False, 5, [])
    assert broker.snapshot(DLQ) == before and ledger.lock is None


@pytest.mark.asyncio
async def test_status_with_an_incomplete_scan_still_reports_what_it_found():
    broker, ids = _dlq_of(5)
    code, result = await replay_status(broker, FakeLedger(), dlq=DLQ, source_queue=SOURCE, event_id=ids[1],
                                       max_scan=3)
    assert (code, result["result"], result["scan_complete"], len(result["dlq_copies"])) == (
        ExitCode.OK, "ok", False, 1)

    ledger = FakeLedger(records={ids[4]: {"state": LedgerState.COMPLETED, "replay_id": str(uuid.uuid4())}})
    code, result = await replay_status(broker, ledger, dlq=DLQ, source_queue=SOURCE, event_id=ids[4], max_scan=3)
    assert (code, result["result"], result["ledger"]["state"]) == (ExitCode.OK, "ok", LedgerState.COMPLETED)


@pytest.mark.asyncio
async def test_status_calls_an_id_unknown_only_after_a_complete_scan():
    broker, _ = _dlq_of(5)
    code, result = await replay_status(broker, FakeLedger(), dlq=DLQ, source_queue=SOURCE,
                                       event_id=str(uuid.uuid4()), max_scan=5)
    assert (code, result["result"], result["scan_complete"]) == (ExitCode.UNKNOWN_ID, "unknown_event_id", True)


# ---------------------------------------------------------------- pre-production hardening: interruption (L4)


def _audit_lines(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == "notification_dlq.replay"]


@pytest.mark.asyncio
async def test_a_cancelled_replay_records_the_interruption_and_keeps_the_record_unresolved(caplog):
    broker, ids = three_message_dlq()
    broker.publish_mode = "enqueue_then_hang"  # the copy reached the queue; the confirm never arrives
    ledger = FakeLedger()

    with caplog.at_level(logging.INFO, logger="notification-service.notification_dlq_replay"):
        task = asyncio.create_task(do_replay(broker, ledger, ids[0]))
        while not broker.queues[SOURCE]:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    record = ledger.records[ids[0]]
    assert record["state"] == LedgerState.PUBLISHING  # unresolved: the copy may exist
    assert record["history"][-1]["outcome"] == "interrupted"
    assert ledger.lock is None  # the session closed cleanly: the lock is released
    assert [m.seq for m in broker.queues[DLQ]] == [1, 2, 3]  # the original was never acknowledged
    [line] = _audit_lines(caplog)
    assert (line.outcome, line.exit_code, line.interrupted_during, line.ledger_state) == (
        "interrupted", None, "publishing", LedgerState.PUBLISHING)
    assert line.ledger_history_written is True and line.error_class == "CancelledError"
    assert line.event_id == ids[0] and line.operator == "ops.alex" and line.replay_id == record["replay_id"]

    code, result = await do_replay(broker, ledger, ids[0])
    assert (code, result["result"]) == (ExitCode.REFUSED, "previous_replay_unresolved")


@pytest.mark.asyncio
async def test_ctrl_c_while_acknowledging_keeps_the_published_state(caplog):
    broker, ids = three_message_dlq()
    broker.ack_mode = "interrupt"
    ledger = FakeLedger()

    with caplog.at_level(logging.INFO, logger="notification-service.notification_dlq_replay"):
        with pytest.raises(asyncio.CancelledError):
            await do_replay(broker, ledger, ids[0])

    assert ledger.records[ids[0]]["state"] == LedgerState.PUBLISHED
    [line] = _audit_lines(caplog)
    assert (line.outcome, line.interrupted_during, line.ledger_state) == (
        "interrupted", "published", LedgerState.PUBLISHED)


@pytest.mark.asyncio
async def test_keyboard_interrupt_is_audited_and_re_raised(caplog):
    broker, ids = three_message_dlq()

    def interrupt(b, queue, stored):
        raise KeyboardInterrupt

    broker.on_publish = interrupt
    ledger = FakeLedger()
    with caplog.at_level(logging.INFO, logger="notification-service.notification_dlq_replay"):
        with pytest.raises(KeyboardInterrupt):
            await do_replay(broker, ledger, ids[0])

    assert ledger.records[ids[0]]["state"] == LedgerState.PUBLISHING
    assert ledger.records[ids[0]]["history"][-1]["outcome"] == "interrupted"
    [line] = _audit_lines(caplog)
    assert (line.outcome, line.error_class) == ("interrupted", "KeyboardInterrupt")


@pytest.mark.asyncio
async def test_an_interruption_before_publishing_writes_no_record(caplog):
    broker, ids = three_message_dlq()

    async def interrupt(b):
        raise asyncio.CancelledError

    broker.on_get = interrupt
    ledger = FakeLedger()
    with caplog.at_level(logging.INFO, logger="notification-service.notification_dlq_replay"):
        with pytest.raises(asyncio.CancelledError):
            await do_replay(broker, ledger, ids[0])

    assert ledger.records == {} and ledger.lock is None
    assert [m.seq for m in broker.queues[DLQ]] == [1, 2, 3] and not broker.queues[SOURCE]
    [line] = _audit_lines(caplog)
    assert (line.outcome, line.interrupted_during, line.ledger_state, line.ledger_history_written) == (
        "interrupted", "scanning", None, False)


@pytest.mark.asyncio
async def test_a_hanging_ledger_cannot_hold_up_an_interruption(caplog, monkeypatch):
    monkeypatch.setattr(dlq_mod, "INTERRUPTION_LEDGER_TIMEOUT_SECONDS", 0.05)
    broker, ids = three_message_dlq()
    broker.ack_mode = "interrupt"

    class HangsOnInterruption(FakeLedger):
        async def put(self, event_id, record):
            if record["history"] and record["history"][-1]["outcome"] == "interrupted":
                await asyncio.Event().wait()
            await super().put(event_id, record)

    ledger = HangsOnInterruption()
    with caplog.at_level(logging.INFO, logger="notification-service.notification_dlq_replay"):
        with pytest.raises(asyncio.CancelledError):
            await do_replay(broker, ledger, ids[0])

    assert ledger.records[ids[0]]["state"] == LedgerState.PUBLISHED  # unchanged, still blocking
    [line] = _audit_lines(caplog)
    assert (line.outcome, line.ledger_history_written) == ("interrupted", False)


# ---------------------------------------------------------------- pre-production hardening: ledger (L5 and fail-closed reads)


@pytest.mark.asyncio
async def test_a_failed_final_ledger_write_reports_success_but_blocks_the_next_replay():
    broker, ids = three_message_dlq()
    ledger = FakeLedger(put_fails_from_state=LedgerState.COMPLETED)

    code, result = await do_replay(broker, ledger, ids[0])
    assert (code, result["result"], result["ledger_write_failed"]) == (ExitCode.OK, "replayed", True)
    assert ledger.records[ids[0]]["state"] == LedgerState.PUBLISHED  # stale

    code, result = await do_replay(broker, ledger, ids[0])  # the original is gone anyway
    assert (code, result["result"]) == (ExitCode.UNKNOWN_ID, "unknown_event_id")
    broker.add(DLQ, broker.queues[SOURCE][0].body, death())  # e.g. a producer duplicate of the same event
    code, result = await do_replay(broker, ledger, ids[0])
    assert (code, result["result"]) == (ExitCode.REFUSED, "previous_replay_unresolved")


@pytest.mark.parametrize("raw", ["{not json", "[1, 2]", "\"completed\"", "null"])
@pytest.mark.asyncio
async def test_a_damaged_ledger_record_is_an_error_never_no_record(raw):
    broker, ids = three_message_dlq()
    redis = _FakeRedis()
    redis.data[f"notification:dlq_replay:{DLQ}:{ids[0]}"] = raw
    ledger = tool.RedisReplayLedger(redis, dlq=DLQ)

    code, result = await do_replay(broker, ledger, ids[0])
    assert (code, result["result"]) == (ExitCode.UNAVAILABLE, "ledger_unavailable")
    code, result = await replay_status(broker, ledger, dlq=DLQ, source_queue=SOURCE, event_id=ids[0])
    assert (code, result["result"]) == (ExitCode.UNAVAILABLE, "ledger_unavailable")
    assert not [op for op in broker.ops if op[0] in {"publish", "ack"}]


@pytest.mark.parametrize("record", [{}, {"state": None}, {"state": "someday"}, {"history": []}])
@pytest.mark.asyncio
async def test_a_record_without_a_known_state_blocks_replay(record):
    broker, ids = three_message_dlq()
    ledger = FakeLedger(records={ids[0]: record})
    code, result = await do_replay(broker, ledger, ids[0])
    assert (code, result["result"]) == (ExitCode.REFUSED, "previous_replay_unresolved")
    assert not [op for op in broker.ops if op[0] in {"publish", "ack"}]


@pytest.mark.asyncio
async def test_a_publish_failed_record_still_allows_a_new_attempt():
    broker, ids = three_message_dlq()
    ledger = FakeLedger(records={ids[0]: {"state": LedgerState.PUBLISH_FAILED, "replay_id": str(uuid.uuid4())}})
    code, result = await do_replay(broker, ledger, ids[0])
    assert (code, result["result"]) == (ExitCode.OK, "replayed")
