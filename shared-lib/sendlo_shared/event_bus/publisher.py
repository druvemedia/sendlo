"""Typed event publishing on top of `RabbitMQClient`.

Prefer this over calling `RabbitMQClient.publish` directly: it fixes the
exchange to `DEFAULT_EVENTS_EXCHANGE` (so every service agrees on where
events live), derives the routing key from the event's own `event_name`,
and propagates the current request's correlation id automatically if the
event doesn't already carry one.
"""

from sendlo_shared.constants import DEFAULT_EVENTS_EXCHANGE
from sendlo_shared.event_bus.events import BaseEvent
from sendlo_shared.logging import get_current_request_id, get_logger
from sendlo_shared.rabbitmq import RabbitMQClient

logger = get_logger("sendlo.event_bus")


class EventPublisher:
    """Publishes typed domain events to the shared events exchange."""

    def __init__(
        self, rabbitmq_client: RabbitMQClient, *, exchange_name: str = DEFAULT_EVENTS_EXCHANGE
    ) -> None:
        self._client = rabbitmq_client
        self._exchange_name = exchange_name

    async def publish(self, event: BaseEvent, *, require_route: bool = False) -> None:
        """Publish `event`, routed by its `event_name`, tagged with a correlation id.

        `require_route=True` raises `UnroutableMessageError` when nothing consumes it — see
        `RabbitMQClient.publish`.
        """
        correlation_id = event.correlation_id or get_current_request_id()
        payload = event.model_dump(mode="json")
        payload["correlation_id"] = correlation_id

        await self._client.publish(
            exchange_name=self._exchange_name,
            routing_key=event.event_name,
            payload=payload,
            correlation_id=correlation_id,
            require_route=require_route,
        )
        logger.info(
            "event_bus.published",
            extra={
                "event_id": event.event_id,
                "event_name": event.event_name,
                "correlation_id": correlation_id,
            },
        )
