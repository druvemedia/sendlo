"""Unified Notifications Phase 2 (E3): the DLQ tool against a real RabbitMQ (and Redis).

The unit tests drive the tool with an in-memory broker that *models* classic-
queue behaviour. These tests check that model against the real broker CI
already starts (docker-compose `rabbitmq`, RabbitMQ 3.13): `basic.get` without
ack plus closing the connection returns every message unchanged and in order,
an acknowledgement removes exactly one message, and an unroutable publish
comes back as a definite failure. They also cover a connection lost after
the acknowledgement (through a loopback TCP proxy the test can cut), the lock
between a running `inspect` and a `replay`, and the CLI end to end.

Safety:
- Only loopback brokers (localhost / 127.0.0.1 / ::1) are used, from the
  service's own settings; anything else is skipped, so these tests can never
  reach a deployed broker. The proxy listens on 127.0.0.1 only and forwards to
  that same loopback broker.
- Every queue is created by the test with a random `e3_dlq_it_` name and an
  `x-expires` safety net, and only those queues are deleted afterwards. No
  exchange, binding or existing queue is touched.
- Messages are synthetic. Redis keys are test-owned (named after the random
  queue) and deleted afterwards.

Without a reachable local broker the tests skip, except in CI (`CI=true`),
where they fail instead, so CI always exercises them.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import aio_pika
import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.services.notification_dlq_replay import (
    REPLAY_COUNT_HEADER,
    REPLAY_ID_HEADER,
    ExitCode,
    LedgerState,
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


async def _replay(amqp_url, source, dlq, event_id, *, broker=None, ledger=None):
    return await replay_one(
        broker or tool.AioPikaDlqBroker(amqp_url), ledger or MemoryLedger(), dlq=dlq, target_queue=source,
        event_id=event_id, operator="ci.integration", replayable_event_names=ROUTING_KEYS,
        session_ending_actions=SESSION_ENDING_SECURITY_ACTIONS,
    )


async def _ready(amqp_url: str, queue_name: str) -> int:
    connection = await aio_pika.connect(amqp_url, timeout=5)
    try:
        channel = await connection.channel()
        return (await channel.declare_queue(queue_name, passive=True)).declaration_result.message_count
    finally:
        await connection.close()


async def _wait_until_ready(amqp_url: str, queue_name: str, expected: int) -> None:
    for _ in range(100):
        if await _ready(amqp_url, queue_name) == expected:
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"{queue_name} never had {expected} ready messages")


@pytest.mark.asyncio
async def test_inspection_returns_every_message_without_acknowledging_or_reordering(amqp_url, queues):
    source, dlq = queues
    events = await _dead_letter(amqp_url, source, dlq, 4)
    # Nothing reads the DLQ before the inspection: any `redelivered` flag below was set by it.

    code, result = await inspect_dlq(tool.AioPikaDlqBroker(amqp_url), MemoryLedger(), dlq=dlq, source_queue=source)

    assert code == ExitCode.OK and result["scan_complete"] is True and result["ready_count"] == 4
    assert [m["event_id"] for m in result["messages"]] == [event_id for event_id, _ in events]
    for message in result["messages"]:
        assert (message["schema_status"], message["death_reason"], message["dead_lettered_from"]) == (
            "valid", "rejected", source)
        assert message["death_count"] == 1 and message["first_dead_lettered_at"] is not None

    after = await _snapshot(amqp_url, dlq)
    assert [m["body"] for m in after] == [body for _, body in events]  # unchanged, same order
    assert [m["correlation_id"] for m in after] == [f"corr-{event_id[:8]}" for event_id, _ in events]
    assert all(m["redelivered"] for m in after)  # the one documented trace of the inspection's read
    assert not await _snapshot(amqp_url, source)


@pytest.mark.asyncio
async def test_a_dead_lettered_message_is_not_marked_redelivered_until_something_reads_it(amqp_url, queues):
    # The control for the test above: the flag is not there from dead-lettering itself.
    source, dlq = queues
    await _dead_letter(amqp_url, source, dlq, 2)
    first_read = await _snapshot(amqp_url, dlq)
    assert [m["redelivered"] for m in first_read] == [False, False]
    assert [m["redelivered"] for m in await _snapshot(amqp_url, dlq)] == [True, True]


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


# ---------------------------------------------------------------- connection lost after the acknowledgement


class _CuttableProxy:
    """A TCP proxy on 127.0.0.1 in front of the loopback test broker. `cut()` aborts every
    connection through it at once, like a network failure: the broker sees its socket
    close (and returns the messages that connection held); the client sees a reset."""

    def __init__(self, host: str, port: int) -> None:
        self._host, self._port = host, port
        self._writers: list[asyncio.StreamWriter] = []
        self.port = 0

    async def __aenter__(self) -> _CuttableProxy:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc) -> None:
        self.cut()
        self._server.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._server.wait_closed(), 5)

    def url(self, amqp_url: str) -> str:
        parts = urlsplit(amqp_url)
        userinfo = parts.netloc.rsplit("@", 1)[0] + "@" if "@" in parts.netloc else ""
        return urlunsplit(parts._replace(netloc=f"{userinfo}127.0.0.1:{self.port}"))

    def cut(self) -> None:
        for writer in self._writers:
            writer.transport.abort()
        self._writers.clear()

    async def _handle(self, client_reader, client_writer) -> None:
        try:
            upstream_reader, upstream_writer = await asyncio.open_connection(self._host, self._port)
        except OSError:
            client_writer.transport.abort()
            return
        self._writers += [client_writer, upstream_writer]
        await asyncio.gather(self._pipe(client_reader, upstream_writer), self._pipe(upstream_reader, client_writer),
                             return_exceptions=True)

    @staticmethod
    async def _pipe(reader, writer) -> None:
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()


class _CutAtAckBroker(tool.AioPikaDlqBroker):
    """Cuts the network at the acknowledgement: either instead of it (the ack is lost with
    the connection) or right after it was written (it may or may not have arrived)."""

    def __init__(self, amqp_url: str, proxy: _CuttableProxy, *, send_ack: bool) -> None:
        super().__init__(amqp_url)
        self._proxy, self._send_ack = proxy, send_ack

    @contextlib.asynccontextmanager
    async def session(self):
        async with super().session() as session:
            ack = session.ack

            async def ack_then_cut(message):
                if self._send_ack:
                    await ack(message)
                self._proxy.cut()

            session.ack = ack_then_cut
            yield session


@pytest.mark.parametrize("send_ack", [False, True])
@pytest.mark.asyncio
async def test_a_connection_lost_at_the_acknowledgement_is_unverified_never_completed(amqp_url, queues, send_ack):
    source, dlq = queues
    events = await _dead_letter(amqp_url, source, dlq, 2)
    (chosen_id, chosen_body), (_, other_body) = events
    target = urlsplit(amqp_url)
    ledger = MemoryLedger()

    async with _CuttableProxy(target.hostname, target.port or 5672) as proxy:
        broker = _CutAtAckBroker(proxy.url(amqp_url), proxy, send_ack=send_ack)
        code, result = await _replay(amqp_url, source, dlq, chosen_id, broker=broker, ledger=ledger)

    assert (code, result["result"]) == (ExitCode.ACK_UNCONFIRMED, "published_ack_unverified")
    assert result["published"] is True and result["connection_closed_cleanly"] is False
    assert ledger.records[chosen_id]["state"] == LedgerState.ACK_UNCONFIRMED
    assert ledger.lock is not None and result["lock_kept_until_expiry"] is True  # left to expire

    copies = await _snapshot(amqp_url, source)
    assert [m["body"] for m in copies] == [chosen_body]  # the copy was confirmed before the cut
    if not send_ack:
        # The acknowledgement never reached the broker: once it saw the connection close,
        # it handed the original back. The tool had not claimed otherwise.
        await _wait_until_ready(amqp_url, dlq, 2)
        assert sorted(m["body"] for m in await _snapshot(amqp_url, dlq)) == sorted([chosen_body, other_body])

    ledger.lock = None  # the kept lock expires
    code, result = await _replay(amqp_url, source, dlq, chosen_id, ledger=ledger)
    if send_ack:
        # Whether that acknowledgement arrived is unknowable from the client: either the
        # original is gone (unknown id) or it is back and the record refuses it.
        assert (code, result["result"]) in {(ExitCode.UNKNOWN_ID, "unknown_event_id"),
                                            (ExitCode.REFUSED, "previous_replay_unresolved")}
    else:
        assert (code, result["result"]) == (ExitCode.REFUSED, "previous_replay_unresolved")
    assert len(await _snapshot(amqp_url, source)) == 1  # never a second copy


# ---------------------------------------------------------------- inspect holding the queue vs a replay


class _PausingBroker(tool.AioPikaDlqBroker):
    """Pauses a scan once it holds every message of the queue."""

    def __init__(self, amqp_url: str, holding: asyncio.Event, release: asyncio.Event) -> None:
        super().__init__(amqp_url)
        self._holding, self._release = holding, release

    @contextlib.asynccontextmanager
    async def session(self):
        async with super().session() as session:
            get = session.get

            async def get_then_pause(queue):
                message = await get(queue)
                if message is None:
                    self._holding.set()
                    await self._release.wait()
                return message

            session.get = get_then_pause
            yield session


@pytest.mark.asyncio
async def test_a_replay_is_refused_while_inspect_holds_the_queue(amqp_url, queues):
    source, dlq = queues
    events = await _dead_letter(amqp_url, source, dlq, 3)
    ledger = MemoryLedger()
    holding, release = asyncio.Event(), asyncio.Event()

    inspection = asyncio.create_task(
        inspect_dlq(_PausingBroker(amqp_url, holding, release), ledger, dlq=dlq, source_queue=source))
    try:
        await asyncio.wait_for(holding.wait(), 10)
        assert await _ready(amqp_url, dlq) == 0  # to anyone else the queue now looks empty
        code, result = await _replay(amqp_url, source, dlq, events[1][0], ledger=ledger)
        assert (code, result["result"]) == (ExitCode.REFUSED, "another_dlq_operation_in_progress")
    finally:
        release.set()
    code, result = await inspection
    assert (code, result["scanned"], result["lock"]) == (ExitCode.OK, 3, "held")
    assert ledger.lock is None

    assert [m["body"] for m in await _snapshot(amqp_url, dlq)] == [body for _, body in events]
    assert not await _snapshot(amqp_url, source)
    code, result = await _replay(amqp_url, source, dlq, events[1][0], ledger=ledger)  # now it may run
    assert (code, result["result"]) == (ExitCode.OK, "replayed")


# ---------------------------------------------------------------- the CLI end to end


async def _run_cli(env: dict, cwd: Path, *args: str) -> tuple[int, dict]:
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "app.workers.notification_dlq_tool", *args,
        env=env, cwd=str(cwd), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(process.communicate(), 120)
    lines = stdout.decode().strip().splitlines()
    assert lines, stderr.decode()[-2000:]
    result = json.loads(lines[-1])  # the result is always the last line of stdout
    assert result["exit_code"] == process.returncode, stderr.decode()[-2000:]
    return process.returncode, result


@pytest.mark.asyncio
async def test_the_cli_end_to_end_against_real_rabbitmq_and_redis(amqp_url, queues, tmp_path):
    from sendlo_shared.redis import RedisClient

    settings = get_settings()
    if not _loopback(settings.redis_url):
        pytest.skip("Redis is not on a loopback host: these tests never use a remote Redis")
    redis = RedisClient(settings.redis_url)
    try:
        try:
            await redis.client.ping()
        except Exception:  # noqa: BLE001
            _unavailable("Redis")
        source, dlq = queues
        (first_id, _), (second_id, second_body) = await _dead_letter(amqp_url, source, dlq, 2)
        service_root = Path(__file__).resolve().parents[1]
        env = {
            **os.environ,
            "RABBITMQ_URL": amqp_url,
            "REDIS_URL": settings.redis_url,
            "NOTIFICATION_EVENTS_QUEUE": source,  # the tool derives `<source>.dlq` from it
            "PYTHONPATH": os.pathsep.join(p for p in (str(service_root), os.environ.get("PYTHONPATH", "")) if p),
        }
        try:
            code, result = await _run_cli(env, tmp_path, "inspect")
            assert (code, result["result"], result["scanned"], result["lock"]) == (0, "ok", 2, "held")

            code, result = await _run_cli(env, tmp_path, "status", "--event-id", second_id)
            assert (code, result["ledger"], len(result["dlq_copies"])) == (0, None, 1)

            code, result = await _run_cli(env, tmp_path, "status", "--event-id", f"{second_id}\n")
            assert (code, result["result"]) == (2, "malformed_event_id")

            code, result = await _run_cli(env, tmp_path, "replay", "--event-id", second_id, "--operator", "ci.e2e")
            assert (code, result["result"], result["acknowledged"]) == (0, "replayed", True)
            assert "lock_kept_until_expiry" not in result

            code, result = await _run_cli(env, tmp_path, "status", "--event-id", second_id)
            assert (code, result["ledger"]["state"], result["dlq_copies"]) == (0, LedgerState.COMPLETED, [])
            assert result["ledger"]["history"][-1]["operator"] == "ci.e2e"

            code, result = await _run_cli(env, tmp_path, "replay", "--event-id", second_id, "--operator", "ci.e2e")
            assert (code, result["result"]) == (3, "unknown_event_id")  # the original is gone

            assert [m["body"] for m in await _snapshot(amqp_url, source)] == [second_body]
            remaining = await _snapshot(amqp_url, dlq)
            assert [json.loads(m["body"])["event_id"] for m in remaining] == [first_id]
            assert await redis.client.exists(f"{tool.LEDGER_KEY_PREFIX}:lock:{dlq}") == 0
        finally:
            await redis.client.delete(  # only this test's keys
                f"{tool.LEDGER_KEY_PREFIX}:lock:{dlq}",
                f"{tool.LEDGER_KEY_PREFIX}:{dlq}:{first_id}",
                f"{tool.LEDGER_KEY_PREFIX}:{dlq}:{second_id}",
            )
    finally:
        await redis.close()
