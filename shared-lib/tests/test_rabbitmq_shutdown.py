"""What happens to messages when a consumer is told to stop — real RabbitMQ and Redis, as in
`test_event_bus_idempotency.py`."""

import asyncio
import signal
import threading
import uuid
from urllib.parse import urlsplit

import aio_pika
import pytest
import pytest_asyncio

from redis_test_utils import isolated_redis_url
from sendlo_shared.config import get_base_settings
from sendlo_shared.event_bus import CommentReceivedEvent, EventConsumer, EventPublisher
from sendlo_shared.rabbitmq import RabbitMQClient, RetryPolicy, dead_letter_queue_arguments, declare_dead_letter_queue
from sendlo_shared.rabbitmq.retry import ATTEMPT_HEADER, retry_queue_name
from sendlo_shared.redis import RedisClient
from sendlo_shared.worker_shutdown import _supervise, serve_until_shutdown

pytestmark = pytest.mark.asyncio

RABBITMQ_URL = get_base_settings().rabbitmq_url
RETRY_POLICY = RetryPolicy(delays_seconds=(0.2,), is_transient=lambda exc: isinstance(exc, ConnectionError))


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(isolated_redis_url())
    await client.client.flushdb()
    yield client
    await client.close()


class _Bench:
    """One queue (with a dead-letter queue), a publisher, and consumers that come and go like worker processes."""

    def __init__(self, redis_client: RedisClient, retry_policy: RetryPolicy | None) -> None:
        self.redis = redis_client
        self.retry_policy = retry_policy
        self.queue = f"test-shutdown-{uuid.uuid4().hex[:8]}"
        self.dead_key = f"{self.queue}.dead"
        self.admin = RabbitMQClient(RABBITMQ_URL)

    async def start(self, handler, *, url: str = RABBITMQ_URL, **options) -> RabbitMQClient:
        client = RabbitMQClient(url)
        await client.connect()
        await EventConsumer(client, redis_client=self.redis).consume(
            queue_name=self.queue,
            routing_keys=[f"{self.queue}.key"],
            handler=handler,
            queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=self.dead_key),
            retry_policy=self.retry_policy,
            **options,
        )
        return client

    async def publish(self) -> str:
        event = CommentReceivedEvent(
            instagram_account_id="a", media_id="m", comment_id=uuid.uuid4().hex, commenter_instagram_id="u",
            comment_text="hi",
        )
        await self.admin.channel.default_exchange.publish(
            _message(event), routing_key=self.queue
        )
        return event.event_id

    async def waiting(self) -> int:
        """Messages in the queue right now. Unacknowledged ones aren't counted until their consumer is gone."""
        # Not `channel.declare_queue`: aio-pika answers a repeated one from its cache, with the old count.
        channel = await self.admin.channel.get_underlay_channel()
        return (await channel.queue_declare(self.queue, passive=True)).message_count

    async def assert_nothing_left(self) -> None:
        """Neither queued, nor dead-lettered, nor left unacknowledged by a consumer that is gone. RabbitMQ updates the
        counts a moment after an acknowledgement, hence the wait."""
        async def empty() -> bool:
            return (await self.waiting(), await self.dead()) == (0, 0)

        await _until(empty)

    async def dead(self) -> int:
        channel = await self.admin.channel.get_underlay_channel()
        return (await channel.queue_declare(f"{self.queue}.dlq", passive=True)).message_count


def _message(event):
    return aio_pika.Message(body=event.model_dump_json().encode(), delivery_mode=aio_pika.DeliveryMode.PERSISTENT)


@pytest_asyncio.fixture(params=[None, RETRY_POLICY], ids=["no-retry", "retry"])
async def bench(redis_client, request):
    """With and without a retry policy: the two settle messages in different code, and a stop must treat them alike."""
    bench = _Bench(redis_client, request.param)
    await bench.admin.connect()
    await declare_dead_letter_queue(bench.admin, queue_name=bench.queue, routing_key=bench.dead_key)
    yield bench
    await bench.admin.channel.queue_delete(bench.queue)
    await bench.admin.channel.queue_delete(f"{bench.queue}.dlq")
    for delay in RETRY_POLICY.delays_seconds:
        await bench.admin.channel.queue_delete(retry_queue_name(bench.queue, delay))
    await bench.admin.close()


async def _until(condition, *, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while True:
            result = condition()
            if asyncio.iscoroutine(result):
                result = await result
            if result:
                return
            await asyncio.sleep(0.02)


async def test_idle_consumer_stops_immediately(bench):
    client = await bench.start(lambda event: asyncio.sleep(0))
    async with asyncio.timeout(2):
        assert await client.stop_consuming(timeout=20)
        await client.close()


async def test_active_message_finishes_and_is_acknowledged_once(bench):
    started, handled = asyncio.Event(), []

    async def handler(event):
        started.set()
        await asyncio.sleep(0.5)
        handled.append(event.event_id)

    client = await bench.start(handler)
    event_id = await bench.publish()
    await started.wait()

    assert await client.stop_consuming(timeout=5)
    late = await bench.publish()  # arrives after the stop: not taken
    await asyncio.sleep(0.3)
    await client.close()

    assert handled == [event_id]
    await _until(lambda: _equals(bench.waiting, 1))

    other = await bench.start(handler)
    await _until(lambda: len(handled) == 2)
    assert handled == [event_id, late]
    await other.close()
    await bench.assert_nothing_left()


async def _equals(read, expected) -> bool:
    return await read() == expected


async def test_unfinished_message_goes_back_to_the_queue_and_is_handled_again(bench):
    """The grace period ran out. The Redis marker has to be gone too, or the next consumer would skip the message."""
    started = asyncio.Event()

    async def stuck(event):
        started.set()
        await asyncio.sleep(3600)

    client = await bench.start(stuck)
    event_id = await bench.publish()
    await started.wait()
    assert not await client.stop_consuming(timeout=0.2)
    await client.close()

    assert await bench.dead() == 0
    handled = []

    async def handler(event):
        handled.append(event.event_id)

    other = await bench.start(handler)
    await _until(lambda: handled)
    await other.close()
    assert handled == [event_id]
    assert await bench.waiting() == 0


async def test_unfinished_message_is_dead_lettered_when_repeating_it_is_unsafe(bench):
    started = asyncio.Event()

    async def stuck(event):
        started.set()
        await asyncio.sleep(3600)

    client = await bench.start(stuck, requeue_interrupted=False)
    event_id = await bench.publish()
    await started.wait()
    assert not await client.stop_consuming(timeout=0.2)
    await client.close()

    await _until(lambda: _equals(bench.dead, 1))
    assert await bench.waiting() == 0
    # A replay by an operator must not be taken for a duplicate.
    assert not await bench.redis.client.exists(f"event_processed:{bench.queue}:{event_id}")


@pytest.mark.parametrize("bench", [RETRY_POLICY], indirect=True, ids=["retry"])
async def test_being_cut_off_is_not_counted_as_a_failed_attempt(bench):
    """The first attempt fails, the second is cut off. The message keeps its one failed attempt, so the restarted
    consumer still has the last one, and only its failure dead-letters the message."""
    calls, second = [], asyncio.Event()

    async def fails_then_hangs(event):
        calls.append(event.event_id)
        if len(calls) == 1:
            raise ConnectionError("database is away")
        second.set()
        await asyncio.sleep(3600)

    client = await bench.start(fails_then_hangs)
    event_id = await bench.publish()
    await asyncio.wait_for(second.wait(), 5)
    assert not await client.stop_consuming(timeout=0.2)
    await client.close()

    await _until(lambda: _equals(bench.waiting, 1))
    queue = await bench.admin.channel.get_queue(bench.queue)
    message = await queue.get()
    assert message.headers[ATTEMPT_HEADER] == 1
    await message.nack(requeue=True)
    assert await bench.dead() == 0

    async def fails(event):
        calls.append(event.event_id)
        raise ConnectionError("still away")

    other = await bench.start(fails)
    await _until(lambda: _equals(bench.dead, 1))
    await other.close()
    assert calls == [event_id] * 3


@pytest.mark.parametrize("bench", [RETRY_POLICY], indirect=True, ids=["retry"])
async def test_message_waiting_for_its_retry_survives_a_stop(bench):
    failed, handled = asyncio.Event(), []

    async def fails(event):
        failed.set()
        raise ConnectionError("database is away")

    client = await bench.start(fails)
    event_id = await bench.publish()
    await failed.wait()
    assert await client.stop_consuming(timeout=5)  # waits until the copy is stored and the original acknowledged
    await client.close()

    async def handler(event):
        handled.append(event.event_id)

    other = await bench.start(handler)
    await _until(lambda: handled)
    await other.close()
    assert handled == [event_id]
    await bench.assert_nothing_left()


class _Proxy:
    """Sits between a client and RabbitMQ, so that a test can cut the connection as a network failure would."""

    def __init__(self) -> None:
        self._writers: list[asyncio.StreamWriter] = []

    async def __aenter__(self) -> "_Proxy":
        self._target = urlsplit(RABBITMQ_URL)
        self._server = await asyncio.start_server(self._connect, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        credentials = self._target.netloc.rpartition("@")[0]
        self.url = self._target._replace(netloc=f"{credentials}@127.0.0.1:{port}").geturl()
        return self

    async def __aexit__(self, *exc_info) -> None:
        self.cut()

    def cut(self) -> None:
        """Drops the connection and refuses new ones."""
        self._server.close()
        for writer in self._writers:
            writer.transport.abort()

    async def _connect(self, reader, writer) -> None:
        up_reader, up_writer = await asyncio.open_connection(self._target.hostname, self._target.port or 5672)
        self._writers += [writer, up_writer]
        await asyncio.gather(self._copy(reader, up_writer), self._copy(up_reader, writer), return_exceptions=True)

    @staticmethod
    async def _copy(reader, writer) -> None:
        while data := await reader.read(65536):
            writer.write(data)


@pytest.mark.parametrize("repeatable", [True, False])
async def test_connection_lost_during_shutdown(bench, repeatable):
    """It doesn't hang. The client library cancels the handler and RabbitMQ delivers its message again: it is handled
    then, unless repeating it is unsafe — in that case it is skipped, because nobody can tell what was already done."""
    started, handled = asyncio.Event(), []

    async def handler(event):
        started.set()
        await asyncio.sleep(0.5)
        handled.append(event.event_id)

    async with _Proxy() as proxy:
        client = await bench.start(handler, url=proxy.url, requeue_interrupted=repeatable)
        event_id = await bench.publish()
        await started.wait()
        stopping = asyncio.create_task(client.stop_consuming(timeout=5))
        await asyncio.sleep(0.1)
        proxy.cut()
        async with asyncio.timeout(12):
            await stopping
            await client.close()
    assert handled == []

    other = await bench.start(handler, requeue_interrupted=repeatable)
    await asyncio.sleep(1)
    await bench.assert_nothing_left()
    await other.close()
    assert handled == ([event_id] if repeatable else [])


async def test_unreachable_broker_does_not_hold_up_the_stop(bench, monkeypatch):
    client = await bench.start(lambda event: asyncio.sleep(0))
    queue, _tag = client._consumers[0]

    async def never(*args, **kwargs):
        await asyncio.sleep(3600)

    monkeypatch.setattr(type(queue), "cancel", never)
    async with asyncio.timeout(5):
        assert await client.stop_consuming(timeout=20)
    monkeypatch.undo()
    await client.close()


async def test_sigterm_drains_a_consumer_worker(bench):
    """The whole path of a consumer worker: signal, drain, close."""
    started, handled = asyncio.Event(), []

    async def handler(event):
        started.set()
        await asyncio.sleep(0.5)
        handled.append(event.event_id)

    async def run_forever():
        client = await bench.start(handler)
        try:
            await serve_until_shutdown(client)
        finally:
            await client.close()

    async def stop_while_busy():
        await started.wait()
        signal.raise_signal(signal.SIGTERM)

    await (await bench.start(handler)).close()  # declares the queue
    event_id = await bench.publish()
    stopper = asyncio.create_task(stop_while_busy())
    async with asyncio.timeout(10):
        cut_off = await _supervise(run_forever, grace_seconds=5, signalled=threading.Event())
    await stopper
    assert not cut_off
    assert handled == [event_id]
    await bench.assert_nothing_left()
