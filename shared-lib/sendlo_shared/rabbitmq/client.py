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
import json
import logging
from collections.abc import Awaitable, Callable

import aio_pika
from aio_pika import ExchangeType, Message
from aio_pika.abc import AbstractChannel, AbstractIncomingMessage, AbstractRobustConnection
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


class UnroutableMessageError(Exception):
    """The broker accepted the publish but no queue is bound for its routing key, so the message was dropped."""


class RabbitMQClient:
    """Wraps a robust aio-pika connection with publish/consume helpers."""

    def __init__(self, amqp_url: str) -> None:
        self._amqp_url = amqp_url
        self._connection: AbstractRobustConnection | None = None
        self._channel: AbstractChannel | None = None

    async def connect(self) -> None:
        self._connection = await aio_pika.connect_robust(self._amqp_url)
        self._channel = await self._connection.channel()
        await self._channel.set_qos(prefetch_count=10)

    async def close(self) -> None:
        if self._channel is not None:
            await self._channel.close()
        if self._connection is not None:
            await self._connection.close()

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
                    await handler(payload, message.correlation_id)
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

        if retry_policy is None:
            await queue.consume(_on_message)
            return

        for delay in retry_policy.delays_seconds:
            await self.declare_queue(
                retry_queue_name(queue_name, delay), arguments=retry_queue_arguments(queue_name, delay)
            )

        async def _on_message_with_retry(message: AbstractIncomingMessage) -> None:
            # Not `message.process()`: it rejects (dead-letters) on cancellation too, i.e. on a normal shutdown.
            # Here an interrupted message stays unacked and RabbitMQ redelivers it when the connection closes.
            try:
                try:
                    await handler(json.loads(message.body.decode("utf-8")), message.correlation_id)
                except Exception as exc:
                    await self._retry_or_reject(message, exc, queue_name=queue_name, policy=retry_policy)
                else:
                    await message.ack()
            except Exception:
                # As above: never let this escape and kill the consumer. Reached only when the broker refused the
                # ack/copy/reject; the message is still ours, so hand it back rather than lose it.
                logger.exception("rabbitmq.consume.settle_failed", extra={"queue": queue_name})
                await self._requeue_quietly(message)

        await queue.consume(_on_message_with_retry)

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
