"""Typed event consumption on top of `RabbitMQClient`.

Deserializes each message into its concrete `BaseEvent` subclass (looked up
via `EVENT_REGISTRY` by the message's `event_name`) and sets the logging
correlation-id context for the duration of the handler, so every log line
emitted while processing one comment can be traced back to the request that
originated it, across service boundaries.
"""

import asyncio
from collections.abc import Awaitable, Callable

from sendlo_shared.constants import DEFAULT_EVENTS_EXCHANGE
from sendlo_shared.event_bus.events import EVENT_REGISTRY, BaseEvent
from sendlo_shared.logging import clear_request_context, get_logger, set_request_context
from sendlo_shared.rabbitmq import RabbitMQClient, RetryPolicy
from sendlo_shared.redis import RedisClient

logger = get_logger("sendlo.event_bus")

EventHandler = Callable[[BaseEvent], Awaitable[None]]

# How long a "this event_id was already processed" marker is kept. Bounded
# rather than permanent purely to cap Redis memory growth — RabbitMQ
# redelivers a given message far sooner than this if it's going to at all.
PROCESSED_MARKER_TTL_SECONDS = 7 * 24 * 60 * 60


class EventConsumer:
    """Consumes typed domain events from a durable queue bound to the shared events exchange."""

    def __init__(
        self,
        rabbitmq_client: RabbitMQClient,
        *,
        exchange_name: str = DEFAULT_EVENTS_EXCHANGE,
        redis_client: RedisClient | None = None,
    ) -> None:
        self._client = rabbitmq_client
        self._exchange_name = exchange_name
        self._redis = redis_client

    async def consume(
        self,
        *,
        queue_name: str,
        routing_keys: list[str],
        handler: EventHandler,
        queue_arguments: dict | None = None,
        retry_policy: RetryPolicy | None = None,
        requeue_interrupted: bool = True,
    ) -> None:
        """Bind `queue_name` to the events exchange for `routing_keys` and dispatch to `handler`.

        If this consumer was built with a `redis_client`, an event whose
        `event_id` was already successfully processed is skipped rather than
        re-run — RabbitMQ's at-least-once delivery means the same message
        can arrive twice (a redelivery after a slow ack, a requeue after a
        transient consumer crash), and most handlers (e.g. "send a DM") are
        not naturally safe to run twice.

        `retry_policy` is opt-in — see `RabbitMQClient.consume`.

        `requeue_interrupted=False` sends a message whose handler was cut off
        by a shutdown to the dead-letter queue instead of handling it again —
        for a handler that may already have called Meta or published events.
        """

        async def _dispatch(payload: dict, amqp_correlation_id: str | None) -> None:
            event_name = payload.get("event_name")
            event_cls = EVENT_REGISTRY.get(event_name)
            if event_cls is None:
                logger.warning("event_bus.unknown_event", extra={"event_name": event_name})
                return

            event = event_cls.model_validate(payload)

            # Scoped by queue_name, not just event_id: two independent
            # consumers bound to the same routing key (e.g. instagram-
            # service's automation-matched-consumer and usage-service's
            # usage-event-consumer both consuming automation.matched) must
            # each get their own lock - a global event_id-only key would let
            # whichever consumer wins the race silently block every other
            # consumer's handler from ever running (confirmed production
            # incident). Redelivery to the SAME queue is still deduped,
            # since the key still contains event_id, scoped to the one
            # queue that will ever see that redelivery.
            processed_key = f"event_processed:{queue_name}:{event.event_id}"
            if self._redis is not None:
                is_new = await self._redis.acquire_idempotency_lock(
                    processed_key, ttl_seconds=PROCESSED_MARKER_TTL_SECONDS
                )
                if not is_new:
                    logger.info(
                        "event_bus.duplicate_skipped",
                        extra={"event_id": event.event_id, "event_name": event_name},
                    )
                    return

            correlation_id = event.correlation_id or amqp_correlation_id
            set_request_context(request_id=correlation_id)
            try:
                await handler(event)
            except (Exception, asyncio.CancelledError) as exc:
                # The lock is claimed *before* running the handler (so two
                # concurrent redeliveries can't both process it at once),
                # but a failed attempt didn't actually complete — release
                # it so a legitimate retry (including a manual DLQ replay)
                # isn't permanently blocked by its own failed predecessor.
                # Same for a handler that was cut off: without this, the
                # redelivered message would be skipped as a duplicate and lost.
                # Except where repeating is unsafe and the message can't be
                # dead-lettered because the connection is gone: then the marker
                # stays, and the redelivery is skipped, as it always was.
                keep_marker = (
                    isinstance(exc, asyncio.CancelledError)
                    and not requeue_interrupted
                    and not self._client.can_reject_interrupted
                )
                if self._redis is not None and not keep_marker:
                    await self._redis.release_idempotency_lock(processed_key)
                raise
            finally:
                clear_request_context()

        await self._client.consume(
            queue_name=queue_name,
            routing_keys=routing_keys,
            handler=_dispatch,
            exchange_name=self._exchange_name,
            queue_arguments=queue_arguments,
            retry_policy=retry_policy,
            requeue_interrupted=requeue_interrupted,
        )
