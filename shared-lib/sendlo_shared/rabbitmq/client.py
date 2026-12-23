"""Async RabbitMQ client built on `aio-pika`.

Used by webhook-service to publish comment events and by automation-service
to consume them. Exchange/queue topology (which queue binds to which
routing keys on which exchange) is declared by the caller via `consume`, so
each service stays in control of its own topology while sharing
connection-handling code.

Prefer `sendlo_shared.event_bus` over calling this client directly — it adds
typed events, correlation-id propagation, and consumer idempotency on top of
this raw client.
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable

import aio_pika
from aio_pika import ExchangeType, Message
from aio_pika.abc import AbstractChannel, AbstractIncomingMessage, AbstractQueue, AbstractRobustConnection
from pamqp.commands import Basic

from sendlo_shared.rabbitmq.retry import (
    ATTEMPT_HEADER,
    LAST_ERROR_HEADER,
    RetryPolicy,
    failed_attempts,
    retry_queue_arguments,
    retry_queue_name,
)

logger = logging.getLogger(__name__)

MessageHandler = Callable[[dict, str | None], Awaitable[None]]

# Pause before handing a message back to the broker when it could be neither retried nor rejected, so a broker that
# refuses publishes doesn't cause a hot redelivery loop.
_REQUEUE_PAUSE_SECONDS = 1.0

# Limits for closing down, so that a broker that no longer answers can't hold up a process that is stopping.
_CONSUMER_CANCEL_TIMEOUT_SECONDS = 2.0
_INTERRUPTED_HANDLER_TIMEOUT_SECONDS = 3.0
_CLOSE_TIMEOUT_SECONDS = 3.0


class UnroutableMessageError(Exception):
    """The broker accepted the publish but no queue is bound for its routing key, so the message was dropped."""


class RabbitMQClient:
    """Wraps a robust aio-pika connection with publish/consume helpers."""

    def __init__(self, amqp_url: str) -> None:
        self._amqp_url = amqp_url
        self._connection: AbstractRobustConnection | None = None
        self._channel: AbstractChannel | None = None
        self._consumers: list[tuple[AbstractQueue, str]] = []
        self._in_flight: set[asyncio.Task] = set()
        self._stopping = False
        #: True once `stop_consuming` cuts handlers off over a working connection, so that their messages can still be
        #: rejected. A handler cancelled while this is False lost its connection, and its message will be redelivered.
        self.can_reject_interrupted = False

    async def connect(self) -> None:
        self._stopping = False
        self._connection = await aio_pika.connect_robust(self._amqp_url)
        self._channel = await self._connection.channel()
        await self._channel.set_qos(prefetch_count=10)

    async def close(self) -> None:
        if self._consumers:
            await self.stop_consuming(timeout=_INTERRUPTED_HANDLER_TIMEOUT_SECONDS)
        for resource in (self._channel, self._connection):
            if resource is None:
                continue
            try:
                await asyncio.wait_for(resource.close(), timeout=_CLOSE_TIMEOUT_SECONDS)
            except TimeoutError:
                logger.warning("rabbitmq.close_timed_out", extra={"resource": type(resource).__name__})

    async def stop_consuming(self, *, timeout: float) -> bool:
        """Take no more messages and wait up to `timeout` seconds for the handlers already running. Returns whether
        they all finished.

        A handler still running after that is cancelled, and its message is settled as `consume` describes: never
        acknowledged. Messages delivered but not started stay unacknowledged, so RabbitMQ hands them to another
        consumer when the connection closes.
        """
        self._stopping = True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        consumers, self._consumers = self._consumers, []
        for queue, consumer_tag in consumers:
            try:
                await asyncio.wait_for(
                    queue.cancel(consumer_tag), timeout=min(timeout, _CONSUMER_CANCEL_TIMEOUT_SECONDS)
                )
            except Exception as exc:  # noqa: BLE001 - e.g. broker away: `_stopping` already keeps new messages out
                logger.warning("rabbitmq.consumer_cancel_failed", extra={"exception_type": type(exc).__name__})

        running = set(self._in_flight)
        if running:
            _, running = await asyncio.wait(running, timeout=max(0.0, deadline - loop.time()))
        if not running:
            return True
        logger.warning("rabbitmq.handlers_interrupted", extra={"count": len(running)})
        self.can_reject_interrupted = (
            self._channel is not None and self._channel.is_initialized and not self._channel.is_closed
        )
        for task in running:
            task.cancel()
        await asyncio.wait(running, timeout=_INTERRUPTED_HANDLER_TIMEOUT_SECONDS)
        return False

    async def check_connection(self) -> bool:
        """Used by /health endpoints to verify RabbitMQ connectivity."""
        return self._connection is not None and not self._connection.is_closed

    @property
    def channel(self) -> AbstractChannel:
        if self._channel is None:
            raise RuntimeError("RabbitMQClient.connect() must be called before use")
        return self._channel

    async def declare_exchange(
        self, name: str, *, exchange_type: ExchangeType = ExchangeType.TOPIC, durable: bool = True
    ):
        return await self.channel.declare_exchange(name, exchange_type, durable=durable)

    async def declare_queue(
        self, name: str, *, durable: bool = True, arguments: dict | None = None
    ):
        return await self.channel.declare_queue(name, durable=durable, arguments=arguments)

    async def publish(
        self,
        *,
        exchange_name: str,
        routing_key: str,
        payload: dict,
        exchange_type: ExchangeType = ExchangeType.TOPIC,
        correlation_id: str | None = None,
        require_route: bool = False,
    ) -> None:
        """Publish a JSON payload to `exchange_name` with `routing_key`.

        aio-pika's `Exchange.publish()` awaits the broker's confirmation by
        default (publisher confirms) — this coroutine only returns once
        RabbitMQ has actually accepted the message, and raises if it
        didn't. Callers (e.g. the outbox worker) should only mark their own
        record as delivered *after* this call returns without raising, not
        before.

        `require_route=True` additionally raises `UnroutableMessageError` when no queue is bound for
        `routing_key`. The broker confirms such a publish and then discards the message, so by default this only
        shows up as a lost event; opt in where a consumer is expected to exist.
        """
        exchange = await self.declare_exchange(exchange_name, exchange_type=exchange_type)
        message = Message(
            body=json.dumps(payload).encode("utf-8"),
            content_type="application/json",
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            correlation_id=correlation_id,
        )
        confirmation = await exchange.publish(message, routing_key=routing_key)
        if require_route and isinstance(getattr(confirmation, "delivery", None), Basic.Return):
            raise UnroutableMessageError(f"No queue is bound to {exchange_name!r} for {routing_key!r}")
        logger.info(
            "rabbitmq.publish",
            extra={
                "exchange": exchange_name,
                "routing_key": routing_key,
                "correlation_id": correlation_id,
            },
        )

    async def consume(
        self,
        *,
        queue_name: str,
        handler: MessageHandler,
        exchange_name: str,
        routing_keys: list[str],
        exchange_type: ExchangeType = ExchangeType.TOPIC,
        durable: bool = True,
        queue_arguments: dict | None = None,
        retry_policy: RetryPolicy | None = None,
        requeue_interrupted: bool = True,
    ) -> None:
        """Bind `queue_name` to `exchange_name` for each of `routing_keys`, then consume.

        `handler` receives `(payload, correlation_id)` and acks on success.
        On an unhandled exception, `message.process()` nacks *without*
        requeueing (aio-pika's default) — if `queue_arguments` sets
        `x-dead-letter-exchange`, RabbitMQ routes the failed message there
        instead of requeueing it forever or silently dropping it; if not,
        the message is simply dropped. Pass `queue_arguments` in production.

        `retry_policy` is opt-in: without it, behaviour is exactly the above. With it, a transient failure is
        retried after a delay before the message is finally rejected — see `sendlo_shared.rabbitmq.retry`.

        `requeue_interrupted` decides what happens to a message whose handler is cut off by a shutdown
        (`stop_consuming`). True: it goes back to the queue and is handled again from the start. False: it is
        rejected like a failed one, for handlers whose effects can't safely be repeated without a person looking.
        """
        exchange = await self.declare_exchange(
            exchange_name, exchange_type=exchange_type, durable=durable
        )
        queue = await self.declare_queue(queue_name, durable=durable, arguments=queue_arguments)
        for routing_key in routing_keys:
            await queue.bind(exchange, routing_key=routing_key)

        async def _on_message(message: AbstractIncomingMessage) -> None:
            try:
                async with message.process(ignore_processed=True):
                    payload = json.loads(message.body.decode("utf-8"))
                    try:
                        await handler(payload, message.correlation_id)
                    except asyncio.CancelledError:
                        # Cut off by `stop_consuming`, or by losing the connection. In the second case this fails and
                        # doesn't matter: RabbitMQ delivers an unacknowledged message again by itself.
                        if requeue_interrupted:
                            with contextlib.suppress(Exception):
                                await message.nack(requeue=True)
                        raise
            except Exception:
                # Deliberately NOT re-raised: `message.process()` has
                # already nacked this message on our behalf (dead-lettering
                # it if `queue_arguments` configured a DLX). Letting the
                # exception keep propagating out of this callback risks
                # killing aio-pika's consumer task for the whole queue —
                # confirmed empirically (a failing handler stopped ALL
                # future deliveries, not just that one message) — so this
                # is a correctness fix, not just cleanup.
                logger.exception(
                    "rabbitmq.consume.handler_failed", extra={"queue": queue_name}
                )

        for delay in retry_policy.delays_seconds if retry_policy is not None else ():
            await self.declare_queue(
                retry_queue_name(queue_name, delay), arguments=retry_queue_arguments(queue_name, delay)
            )

        async def _on_message_with_retry(message: AbstractIncomingMessage) -> None:
            # Not `message.process()`: it would settle the message before `_retry_or_reject` can decide about it.
            try:
                try:
                    await handler(json.loads(message.body.decode("utf-8")), message.correlation_id)
                except asyncio.CancelledError:
                    # Cut off, as in `_on_message`. This is not a failed attempt: the message keeps its attempt count.
                    # A cut-off later than this, while settling, leaves the message unacked, so it is delivered again.
                    with contextlib.suppress(Exception):
                        await message.nack(requeue=requeue_interrupted)
                    raise
                except Exception as exc:
                    await self._retry_or_reject(message, exc, queue_name=queue_name, policy=retry_policy)
                else:
                    await message.ack()
            except Exception:
                # As above: never let this escape and kill the consumer. Reached only when the broker refused the
                # ack/copy/reject; the message is still ours, so hand it back rather than lose it.
                logger.exception("rabbitmq.consume.settle_failed", extra={"queue": queue_name})
                await self._requeue_quietly(message)

        on_message = _on_message if retry_policy is None else _on_message_with_retry

        async def _tracked(message: AbstractIncomingMessage) -> None:
            if self._stopping:
                return  # Left unacknowledged on purpose, see `stop_consuming`.
            task = asyncio.current_task()
            assert task is not None
            self._in_flight.add(task)
            try:
                await on_message(message)
            finally:
                self._in_flight.discard(task)

        self._consumers.append((queue, await queue.consume(_tracked)))

    async def _retry_or_reject(
        self, message: AbstractIncomingMessage, exc: Exception, *, queue_name: str, policy: RetryPolicy
    ) -> None:
        attempt = failed_attempts(message.headers) + 1
        transient = policy.is_transient(exc)
        context = {
            "queue": queue_name,
            "correlation_id": message.correlation_id,
            "attempt": attempt,
            "max_attempts": len(policy.delays_seconds) + 1,
            "exception_type": type(exc).__name__,
            "transient": transient,
        }
        if not transient or attempt > len(policy.delays_seconds):
            logger.error("rabbitmq.consume.dead_lettered", extra=context, exc_info=exc)
            await message.reject(requeue=False)
            return

        delay = policy.delays_seconds[attempt - 1]
        # The class name only: an exception's text can contain message content or connection details.
        headers = {ATTEMPT_HEADER: attempt, LAST_ERROR_HEADER: type(exc).__name__}
        confirmation = await self.channel.default_exchange.publish(
            Message(
                body=message.body,
                content_type=message.content_type,
                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                correlation_id=message.correlation_id,
                headers=headers,
            ),
            routing_key=retry_queue_name(queue_name, delay),
        )
        if isinstance(getattr(confirmation, "delivery", None), Basic.Return):
            raise UnroutableMessageError(f"Retry queue for {queue_name!r} is missing")
        await message.ack()
        logger.warning("rabbitmq.consume.retry_scheduled", extra={**context, "retry_in_seconds": delay})

    @staticmethod
    async def _requeue_quietly(message: AbstractIncomingMessage) -> None:
        await asyncio.sleep(_REQUEUE_PAUSE_SECONDS)
        try:
            if not message.processed and not message.channel.is_closed:
                await message.nack(requeue=True)
        except Exception:  # noqa: BLE001 - a dead channel redelivers its unacked messages by itself
            logger.warning("rabbitmq.consume.requeue_failed")
