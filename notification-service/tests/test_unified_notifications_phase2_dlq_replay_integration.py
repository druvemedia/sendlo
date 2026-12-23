"""Unified Notifications Phase 2 (E3): the DLQ tool against a real RabbitMQ (and Redis).

The unit tests drive the tool with an in-memory broker that *models* classic-
queue behaviour. These tests check that model against the real broker CI
already starts (docker-compose `rabbitmq`, RabbitMQ 3.13): `basic.get` without
ack plus closing the connection returns every message unchanged and in order,
an acknowledgement removes exactly one message, and an unroutable publish
comes back as a definite failure.

Safety:
- Only loopback brokers (localhost / 127.0.0.1 / ::1) are used, from the
  service's own settings; anything else is skipped, so these tests can never
  reach a deployed broker.
- Every queue is created by the test with a random `e3_dlq_it_` name and an
  `x-expires` safety net, and only those queues are deleted afterwards. No
  exchange, binding or existing queue is touched.
- Messages are synthetic. Redis keys are test-owned and deleted afterwards.

Without a reachable local broker the tests skip, except in CI (`CI=true`),
where they fail instead, so CI always exercises them.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import uuid
from datetime import UTC, datetime
from urllib.parse import urlsplit

import aio_pika
import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.services.notification_dlq_replay import (
    REPLAY_COUNT_HEADER,
    REPLAY_ID_HEADER,
    ExitCode,
    inspect_dlq,
    replay_one,
)
from app.workers import notification_dlq_tool as tool
from app.workers.notification_event_consumer import ROUTING_KEYS, SESSION_ENDING_SECURITY_ACTIONS

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
QUEUE_SAFETY_EXPIRY_MS = 10 * 60 * 1000  # the broker drops a forgotten test queue after 10 idle minutes


def _loopback(url: str) -> bool:
    return (urlsplit(url).hostname or "") in LOOPBACK_HOSTS


def _unavailable(what: str) -> None:
    if os.environ.get("CI") == "true":
        pytest.fail(f"{what} is not reachable in CI")
    pytest.skip(f"no local {what}")


class MemoryLedger:
    """The tool's ledger interface, in memory: these tests are about RabbitMQ."""

    def __init__(self) -> None:
        self.records: dict[str, dict] = {}
        self.lock: str | None = None

    async def acquire_lock(self, token: str, ttl_seconds: int) -> bool:
        if self.lock is not None:
            return False
        self.lock = token
        return True

    async def release_lock(self, token: str) -> None:
        if self.lock == token:
            self.lock = None

    async def get(self, event_id: str) -> dict | None:
        return self.records.get(event_id)

    async def put(self, event_id: str, record: dict) -> None:
        self.records[event_id] = record


@pytest.fixture
def amqp_url() -> str:
    url = get_settings().rabbitmq_url
    if not _loopback(url):
        pytest.skip("RabbitMQ is not on a loopback host: these tests never use a remote broker")
    return url


@pytest_asyncio.fixture
async def queues(amqp_url):
    """A throwaway source queue that dead-letters into a throwaway `<name>.dlq`.

    The source queue dead-letters through the default exchange straight into
    the DLQ, so the test creates no exchange or binding: only two queues.
    """
    try:
        connection = await aio_pika.connect(amqp_url, timeout=5)
    except Exception:  # noqa: BLE001 - any failure to connect means "no broker here"
        _unavailable("RabbitMQ")
    source = f"e3_dlq_it_{uuid.uuid4().hex}"
    dlq = f"{source}.dlq"
    try:
        channel = await connection.channel()
        await channel.declare_queue(dlq, durable=False, arguments={"x-expires": QUEUE_SAFETY_EXPIRY_MS})
        await channel.declare_queue(source, durable=False, arguments={
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": dlq,
            "x-expires": QUEUE_SAFETY_EXPIRY_MS,
        })
        yield source, dlq
    finally:
        with contextlib.suppress(Exception):
            cleanup = await connection.channel()
            for name in (source, dlq):  # only the queues this test created
                with contextlib.suppress(Exception):
                    await cleanup.queue_delete(name)
        await connection.close()


def _synthetic_event() -> tuple[str, bytes]:
    event_id = str(uuid.uuid4())
    body = {
        "event_id": event_id,
        "event_name": "user.registered",
        "event_version": 1,
        "correlation_id": f"corr-{event_id[:8]}",
        "occurred_at": datetime(2026, 12, 21, 15, 26, 30, tzinfo=UTC).isoformat(),
        "user_id": str(uuid.uuid4()),
        "email": None,
        "phone": None,
    }
    return event_id, json.dumps(body).encode()


async def _dead_letter(amqp_url: str, source: str, dlq: str, count: int) -> list[tuple[str, bytes]]:
    """Publish `count` synthetic events to the source queue and reject each one,
    so RabbitMQ itself dead-letters them into the DLQ (real `x-death` headers)."""
    events = [_synthetic_event() for _ in range(count)]
    connection = await aio_pika.connect(amqp_url, timeout=5)
    try:
        channel = await connection.channel()
        for event_id, body in events:
            await channel.default_exchange.publish(
                aio_pika.Message(body, content_type="application/json", correlation_id=f"corr-{event_id[:8]}",
                                 delivery_mode=aio_pika.DeliveryMode.PERSISTENT),
                routing_key=source,
            )
        queue = await channel.declare_queue(source, passive=True)
        for _ in range(count):
            message = await queue.get(no_ack=False, timeout=5)
            await message.reject(requeue=False)
        await _wait_for_count(channel, dlq, count)
    finally:
        await connection.close()
    return events


async def _wait_for_count(channel, queue_name: str, expected: int) -> None:
    for _ in range(50):
        declared = await channel.declare_queue(queue_name, passive=True)
        if declared.declaration_result.message_count == expected:
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"{queue_name} never reached {expected} messages")


async def _snapshot(amqp_url: str, queue_name: str) -> list[dict]:
    """Every message of `queue_name`, read without acknowledgement and then returned."""
    connection = await aio_pika.connect(amqp_url, timeout=5)
    try:
        channel = await connection.channel()
        queue = await channel.declare_queue(queue_name, passive=True)
        seen = []
        while (message := await queue.get(no_ack=False, fail=False, timeout=5)) is not None:
            seen.append({
                "body": message.body,
                "correlation_id": message.correlation_id,
                "redelivered": message.redelivered,
                "headers": dict(message.headers or {}),
            })
        return seen
    finally:
        await connection.close()  # returns every message read above


async def _replay(amqp_url, source, dlq, event_id, *, broker=None):
    return await replay_one(
        broker or tool.AioPikaDlqBroker(amqp_url), MemoryLedger(), dlq=dlq, target_queue=source,
        event_id=event_id, operator="ci.integration", replayable_event_names=ROUTING_KEYS,
        session_ending_actions=SESSION_ENDING_SECURITY_ACTIONS,
    )


@pytest.mark.asyncio
async def test_inspection_returns_every_message_without_acknowledging_or_reordering(amqp_url, queues):
    source, dlq = queues
    events = await _dead_letter(amqp_url, source, dlq, 4)
    before = await _snapshot(amqp_url, dlq)

    code, result = await inspect_dlq(tool.AioPikaDlqBroker(amqp_url), MemoryLedger(), dlq=dlq, source_queue=source)

    assert code == ExitCode.OK and result["scan_complete"] is True and result["ready_count"] == 4
    assert [m["event_id"] for m in result["messages"]] == [event_id for event_id, _ in events]
    for message in result["messages"]:
        assert (message["schema_status"], message["death_reason"], message["dead_lettered_from"]) == (
            "valid", "rejected", source)
        assert message["death_count"] == 1 and message["first_dead_lettered_at"] is not None

    after = await _snapshot(amqp_url, dlq)
    assert [m["body"] for m in after] == [m["body"] for m in before] == [body for _, body in events]
    assert [m["correlation_id"] for m in after] == [m["correlation_id"] for m in before]
    assert all(m["redelivered"] for m in after)  # the one documented trace of a read
    assert not await _snapshot(amqp_url, source)


@pytest.mark.asyncio
async def test_replay_moves_exactly_the_selected_message(amqp_url, queues):
    source, dlq = queues
    events = await _dead_letter(amqp_url, source, dlq, 3)
    (first_id, first_body), (chosen_id, chosen_body), (last_id, last_body) = events

    code, result = await _replay(amqp_url, source, dlq, chosen_id)

    assert (code, result["result"], result["acknowledged"]) == (ExitCode.OK, "replayed", True)
    copies = await _snapshot(amqp_url, source)
    assert len(copies) == 1
    assert copies[0]["body"] == chosen_body  # byte for byte
    assert copies[0]["correlation_id"] == f"corr-{chosen_id[:8]}"
    assert copies[0]["headers"][REPLAY_ID_HEADER] == result["replay_id"]
    assert copies[0]["headers"][REPLAY_COUNT_HEADER] == 1
    assert "x-death" not in copies[0]["headers"]

    remaining = await _snapshot(amqp_url, dlq)
    assert [m["body"] for m in remaining] == [first_body, last_body]  # unselected: unchanged, same order
    assert [json.loads(m["body"])["event_id"] for m in remaining] == [first_id, last_id]


class _UnroutableTargetBroker(tool.AioPikaDlqBroker):
    """The target queue passes the tool's existence check but is gone when the copy is
    published: the copy is routed to a queue name that does not exist."""

    def __init__(self, amqp_url: str, missing_queue: str) -> None:
        super().__init__(amqp_url)
        self._missing_queue = missing_queue

    @contextlib.asynccontextmanager
    async def session(self):
        async with super().session() as session:
            publish = session.publish_to_queue

            async def to_missing_queue(queue, **kwargs):
                return await publish(self._missing_queue, **kwargs)

            session.publish_to_queue = to_missing_queue
            yield session


@pytest.mark.asyncio
async def test_unroutable_copy_is_a_definite_publish_failure_and_keeps_the_original(amqp_url, queues):
    source, dlq = queues
    events = await _dead_letter(amqp_url, source, dlq, 2)
    before = await _snapshot(amqp_url, dlq)
    missing = f"e3_dlq_it_missing_{uuid.uuid4().hex}"  # never declared

    code, result = await _replay(amqp_url, source, dlq, events[0][0],
                                 broker=_UnroutableTargetBroker(amqp_url, missing))

    assert (code, result["result"], result["published"], result["original_preserved"]) == (
        ExitCode.PUBLISH_FAILED, "publish_failed", False, True)
    after = await _snapshot(amqp_url, dlq)
    assert [m["body"] for m in after] == [m["body"] for m in before]
    assert not await _snapshot(amqp_url, source)


@pytest.mark.asyncio
async def test_lock_release_against_real_redis_only_deletes_its_own_lock():
    from app.core.redis import get_redis_client  # noqa: F401 - same client class the CLI uses
    from sendlo_shared.redis import RedisClient

    url = get_settings().redis_url
    if not _loopback(url):
        pytest.skip("Redis is not on a loopback host: these tests never use a remote Redis")
    client = RedisClient(url)
    try:
        try:
            await client.client.ping()
        except Exception:  # noqa: BLE001
            _unavailable("Redis")
        dlq = f"e3_dlq_it_{uuid.uuid4().hex}.dlq"
        ledger = tool.RedisReplayLedger(client.client, dlq=dlq)
        lock_key = f"{tool.LEDGER_KEY_PREFIX}:lock:{dlq}"
        record_key = f"{tool.LEDGER_KEY_PREFIX}:{dlq}:{uuid.uuid4()}"
        try:
            assert await ledger.acquire_lock("first", 60) is True
            assert 0 < await client.client.ttl(lock_key) <= 60
            assert await ledger.acquire_lock("second", 60) is False
            await client.client.delete(lock_key)  # the first operation's lock expires
            assert await ledger.acquire_lock("second", 60) is True
            await ledger.release_lock("first")  # a late release by the expired operation
            assert await client.client.get(lock_key) == "second"
            await ledger.release_lock("second")
            assert await client.client.exists(lock_key) == 0

            event_id = record_key.rsplit(":", 1)[1]
            await ledger.put(event_id, {"state": "completed"})
            ttl = await client.client.ttl(record_key)
            assert tool.LEDGER_RECORD_TTL_SECONDS - 60 < ttl <= tool.LEDGER_RECORD_TTL_SECONDS
        finally:
            await client.client.delete(lock_key, record_key)  # only this test's keys
    finally:
        await client.close()
