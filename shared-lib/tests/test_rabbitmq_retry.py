"""Opt-in consumer retry and unroutable-publish detection, against real RabbitMQ (see `rabbitmq/retry.py`)."""

import asyncio
import json
import sys
import uuid
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from sendlo_shared.config import get_base_settings
from sendlo_shared.rabbitmq import (
    RabbitMQClient,
    RetryPolicy,
    UnroutableMessageError,
    dead_letter_queue_arguments,
    declare_dead_letter_queue,
)
from sendlo_shared.rabbitmq import client as client_module
from sendlo_shared.rabbitmq.retry import ATTEMPT_HEADER, LAST_ERROR_HEADER, failed_attempts, retry_queue_name

EXCHANGE = "test-retry-exchange"
POLICY = RetryPolicy(delays_seconds=(0.1, 0.2), is_transient=lambda exc: isinstance(exc, ConnectionError))


@pytest_asyncio.fixture
async def broker():
    client = RabbitMQClient(get_base_settings().rabbitmq_url)
    await client.connect()
    queues: list[str] = []

    async def start(handler, *, policy=POLICY) -> str:
        name = f"test-retry-{uuid.uuid4().hex[:8]}"
        queues.append(name)
        await declare_dead_letter_queue(client, queue_name=name, routing_key=f"{name}.dead")
        await client.consume(
            queue_name=name, handler=handler, exchange_name=EXCHANGE, routing_keys=[name],
            queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=f"{name}.dead"), retry_policy=policy,
        )
        return name

    client.start = start
    yield client
    cleanup = RabbitMQClient(get_base_settings().rabbitmq_url)
    await cleanup.connect()
    for name in queues:
        for queue in (name, f"{name}.dlq", *(retry_queue_name(name, d) for d in POLICY.delays_seconds)):
            await cleanup.channel.queue_delete(queue)
    await cleanup.close()
    await client.close()


async def _dead_letter(client, name):
    queue = await client.declare_queue(f"{name}.dlq")
    return await queue.get(no_ack=True, fail=False)


async def _until(condition, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_transient_failure_is_retried_until_it_succeeds(broker):
    calls = []

    async def handler(payload, correlation_id):
        calls.append((payload, correlation_id))
        if len(calls) < 3:
            raise ConnectionError("database is away")

    name = await broker.start(handler)
    await broker.publish(exchange_name=EXCHANGE, routing_key=name, payload={"n": 1}, correlation_id="c-1")
    await _until(lambda: len(calls) == 3)
    await asyncio.sleep(0.3)

    assert calls == [({"n": 1}, "c-1")] * 3
    assert await _dead_letter(broker, name) is None


@pytest.mark.asyncio
async def test_exhausted_retries_dead_letter_once_and_stop(broker):
    calls = []

    async def handler(payload, correlation_id):
        calls.append(payload)
        raise ConnectionError("secret-dsn")

    name = await broker.start(handler)
    await broker.publish(exchange_name=EXCHANGE, routing_key=name, payload={"n": 2}, correlation_id="c-2")
    await _until(lambda: len(calls) == 3)
    await asyncio.sleep(0.6)

    assert len(calls) == 3  # first attempt + one per delay, never more
    dead = await _dead_letter(broker, name)
    assert json.loads(dead.body) == {"n": 2}
    assert dead.correlation_id == "c-2"
    assert dead.headers[ATTEMPT_HEADER] == 2
    assert dead.headers[LAST_ERROR_HEADER] == "ConnectionError"
    assert await _dead_letter(broker, name) is None


@pytest.mark.asyncio
async def test_permanent_failure_is_dead_lettered_without_retry(broker):
    handler = AsyncMock(side_effect=ValueError("malformed"))
    name = await broker.start(handler)
    await broker.publish(exchange_name=EXCHANGE, routing_key=name, payload={"n": 3})
    await asyncio.sleep(0.6)

    assert handler.await_count == 1
    assert json.loads((await _dead_letter(broker, name)).body) == {"n": 3}


@pytest.mark.asyncio
async def test_one_failing_message_does_not_stop_the_others(broker):
    done = []

    async def handler(payload, correlation_id):
        if payload["n"] == 0:
            raise ConnectionError("down")
        done.append(payload["n"])

    name = await broker.start(handler)
    for n in range(4):
        await broker.publish(exchange_name=EXCHANGE, routing_key=name, payload={"n": n})
    await _until(lambda: sorted(done) == [1, 2, 3])


@pytest.mark.asyncio
async def test_message_is_kept_when_the_retry_copy_cannot_be_published(broker, monkeypatch):
    monkeypatch.setattr(client_module, "_REQUEUE_PAUSE_SECONDS", 0.05)
    calls = []

    async def handler(payload, correlation_id):
        calls.append(payload)
        if len(calls) == 1:
            await broker.channel.queue_delete(retry_queue_name(name, 0.1))
            raise ConnectionError("down")

    name = await broker.start(handler)
    await broker.publish(exchange_name=EXCHANGE, routing_key=name, payload={"n": 5})
    await _until(lambda: len(calls) == 2)  # handed back to the broker and redelivered, not lost
    await asyncio.sleep(0.2)
    assert await _dead_letter(broker, name) is None


# A consumer that dies (no cleanup, no connection close) once the broker has confirmed the retry copy, before the ack.
_CRASHING_CONSUMER = """
import asyncio, os, sys
import aio_pika
from sendlo_shared.rabbitmq import RabbitMQClient, RetryPolicy, dead_letter_queue_arguments

url, exchange, name = sys.argv[1:]
publish = aio_pika.Exchange.publish

async def publish_then_die(self, message, routing_key, **kwargs):
    await publish(self, message, routing_key, **kwargs)
    if routing_key.startswith(name + ".retry."):
        os._exit(9)

aio_pika.Exchange.publish = publish_then_die

async def handler(payload, correlation_id):
    raise ConnectionError("database is away")

async def main():
    client = RabbitMQClient(url)
    await client.connect()
    await client.consume(
        queue_name=name, handler=handler, exchange_name=exchange, routing_keys=[name],
        queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=name + ".dead"),
        retry_policy=RetryPolicy(delays_seconds=(0.1, 0.2), is_transient=lambda exc: True),
    )
    await asyncio.sleep(30)

asyncio.run(main())
"""


@pytest.mark.asyncio
async def test_crash_between_the_confirmed_retry_copy_and_the_ack_duplicates_but_never_loses(broker):
    """At-least-once: the original comes back beside its copy, so handlers must be idempotent. Nothing is lost."""
    name = f"test-retry-{uuid.uuid4().hex[:8]}"
    arguments = dead_letter_queue_arguments(dead_letter_routing_key=f"{name}.dead")
    leftovers = (name, f"{name}.dlq", *(retry_queue_name(name, d) for d in POLICY.delays_seconds))
    crashing = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _CRASHING_CONSUMER, get_base_settings().rabbitmq_url, EXCHANGE, name
    )
    try:
        await declare_dead_letter_queue(broker, queue_name=name, routing_key=f"{name}.dead")
        queue = await broker.declare_queue(name, arguments=arguments)
        await queue.bind(await broker.declare_exchange(EXCHANGE), routing_key=name)
        await broker.publish(exchange_name=EXCHANGE, routing_key=name, payload={"n": 8}, correlation_id="c-8")
        assert await asyncio.wait_for(crashing.wait(), 25) == 9  # it died exactly where intended

        calls = []

        async def handler(payload, correlation_id):
            calls.append((payload, correlation_id))

        await broker.consume(queue_name=name, handler=handler, exchange_name=EXCHANGE, routing_keys=[name],
                             queue_arguments=arguments, retry_policy=POLICY)
        await _until(lambda: len(calls) >= 2)
        await asyncio.sleep(0.5)

        assert calls == [({"n": 8}, "c-8")] * 2  # the original and one copy: no loss, no multiplication
        assert await _dead_letter(broker, name) is None
    finally:
        if crashing.returncode is None:
            crashing.kill()
            await crashing.wait()
        for leftover in leftovers:
            await broker.channel.queue_delete(leftover)


@pytest.mark.asyncio
async def test_message_in_flight_when_the_consumer_stops_is_redelivered_not_dead_lettered(broker):
    started = asyncio.Event()

    async def hangs(payload, correlation_id):
        started.set()
        await asyncio.sleep(60)

    stopping = RabbitMQClient(get_base_settings().rabbitmq_url)
    await stopping.connect()
    name = f"test-retry-{uuid.uuid4().hex[:8]}"
    arguments = dead_letter_queue_arguments(dead_letter_routing_key=f"{name}.dead")
    await declare_dead_letter_queue(broker, queue_name=name, routing_key=f"{name}.dead")
    await stopping.consume(queue_name=name, handler=hangs, exchange_name=EXCHANGE, routing_keys=[name],
                           queue_arguments=arguments, retry_policy=POLICY)
    await broker.publish(exchange_name=EXCHANGE, routing_key=name, payload={"n": 6})
    await asyncio.wait_for(started.wait(), 5)
    await stopping.close()
    await asyncio.sleep(0.3)

    queue = await broker.declare_queue(name, arguments=arguments)
    redelivered = await queue.get(no_ack=True, fail=False)
    assert redelivered is not None and json.loads(redelivered.body) == {"n": 6}
    assert await _dead_letter(broker, name) is None
    for leftover in (name, f"{name}.dlq", *(retry_queue_name(name, d) for d in POLICY.delays_seconds)):
        await broker.channel.queue_delete(leftover)


@pytest.mark.asyncio
async def test_without_a_policy_behaviour_is_unchanged(broker):
    """Every existing consumer: one attempt, straight to the DLQ, no retry queues, no extra headers."""
    handler = AsyncMock(side_effect=ConnectionError("down"))
    name = await broker.start(handler, policy=None)
    await broker.publish(exchange_name=EXCHANGE, routing_key=name, payload={"n": 7})
    await asyncio.sleep(0.5)

    assert handler.await_count == 1
    dead = await _dead_letter(broker, name)
    assert json.loads(dead.body) == {"n": 7}
    assert ATTEMPT_HEADER not in dead.headers


@pytest.mark.asyncio
async def test_unroutable_publish_raises_only_when_asked(broker):
    await broker.publish(exchange_name=EXCHANGE, routing_key="nobody-listens", payload={})  # unchanged default
    with pytest.raises(UnroutableMessageError):
        await broker.publish(exchange_name=EXCHANGE, routing_key="nobody-listens", payload={}, require_route=True)

    name = await broker.start(AsyncMock())
    await broker.publish(exchange_name=EXCHANGE, routing_key=name, payload={}, require_route=True)


def test_policy_and_header_validation():
    for delays in ((), (0,), (1, -1)):
        with pytest.raises(ValueError):
            RetryPolicy(delays_seconds=delays, is_transient=lambda exc: True)
    assert [failed_attempts(h) for h in (None, {}, {ATTEMPT_HEADER: "3"}, {ATTEMPT_HEADER: -1}, {ATTEMPT_HEADER: True},
                                         {ATTEMPT_HEADER: 2})] == [0, 0, 0, 0, 0, 2]
