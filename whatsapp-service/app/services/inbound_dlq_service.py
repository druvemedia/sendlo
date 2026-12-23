"""Inspect and replay the inbound consumer's dead-letter queue (`<whatsapp_inbound_queue>.dlq`).

Replaying is safe to repeat: the handler is idempotent in the database (`wa_message_id` is unique, statuses only move
forward), so a message replayed twice changes nothing the second time. That is why this needs no replay ledger, unlike
notification-service's tool, whose events send real notifications.

Messages are taken without acknowledgement and stay owned by a short-lived connection. A replayed message is
acknowledged only after the broker confirmed its copy in the main queue; everything else returns to the DLQ when the
connection closes, including after a crash.
"""

import asyncio
import json

import aio_pika
from pamqp.commands import Basic

from sendlo_shared.exceptions import ConflictException, ExternalServiceException
from sendlo_shared.logging import get_logger
from sendlo_shared.rabbitmq import RabbitMQClient
from sendlo_shared.rabbitmq.retry import LAST_ERROR_HEADER, failed_attempts

logger = get_logger("whatsapp-service.inbound_dlq")

# Upper bound on how deep one call looks into the DLQ for the requested ids.
MAX_SCAN = 1000
_CONNECT_TIMEOUT_SECONDS = 10


def _summary(message) -> dict:
    """What an operator needs to decide, without message content, contact data or the `wamid` (it encodes the
    customer's phone number)."""
    try:
        body = json.loads(message.body)
    except ValueError:
        body = None
    body = body if isinstance(body, dict) else {}
    deaths = (message.headers or {}).get("x-death") or [{}]
    died_at = deaths[0].get("time")
    return {
        "event_id": body.get("event_id"),
        "event_name": body.get("event_name"),
        # webhook-service's `webhook.events.id`, to find the stored raw webhook.
        "webhook_event_id": message.correlation_id,
        "failed_attempts": failed_attempts(message.headers) + 1,
        "last_retried_error": (message.headers or {}).get(LAST_ERROR_HEADER),
        "dead_lettered_at": died_at.isoformat() if hasattr(died_at, "isoformat") else None,
        "readable": bool(body.get("event_id")),
    }


class InboundDlqService:
    def __init__(self, *, rabbitmq_url: str, queue_name: str) -> None:
        self._url = rabbitmq_url
        self._queue_name = queue_name

    async def inspect(self, *, limit: int) -> dict:
        return await self._run(limit=limit, event_ids=None, replay=False)

    async def replay(self, *, limit: int, event_ids: list[str] | None, dry_run: bool) -> dict:
        return await self._run(limit=limit, event_ids=event_ids, replay=not dry_run)

    async def _run(self, *, limit: int, event_ids: list[str] | None, replay: bool) -> dict:
        client = RabbitMQClient(self._url)
        try:
            await asyncio.wait_for(client.connect(), _CONNECT_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001 - reported to the caller without connection details
            logger.warning("whatsapp_inbound_dlq.broker_unavailable", extra={"exception_type": type(exc).__name__})
            raise ExternalServiceException("The message broker is unavailable") from exc
        try:
            return await self._scan(client, limit=limit, event_ids=event_ids, replay=replay)
        finally:
            await client.close()

    async def _scan(self, client: RabbitMQClient, *, limit: int, event_ids: list[str] | None, replay: bool) -> dict:
        dlq = await client.declare_queue(f"{self._queue_name}.dlq")
        depth = dlq.declaration_result.message_count
        wanted = set(event_ids) if event_ids is not None else None
        selected: list[dict] = []
        # Bounded by the depth at the start, so a message that fails again during this call isn't picked up twice.
        for _ in range(min(depth, MAX_SCAN)):
            if len(selected) >= limit or (wanted is not None and not wanted):
                break
            message = await dlq.get(no_ack=False, fail=False)
            if message is None:
                break
            summary = _summary(message)
            if wanted is not None:
                if summary["event_id"] not in wanted:
                    continue
                wanted.discard(summary["event_id"])
            if replay:
                if not summary["readable"]:
                    continue  # could only fail again; stays in the DLQ for a human
                await self._publish_copy(client, message)
                await message.ack()
            selected.append(summary)
        return {
            "queue": f"{self._queue_name}.dlq",
            "depth": depth,
            "replayed": len(selected) if replay else 0,
            "messages": selected,
            "not_found": sorted(wanted) if wanted else [],
        }

    async def _publish_copy(self, client: RabbitMQClient, message) -> None:
        confirmation = await client.channel.default_exchange.publish(
            aio_pika.Message(
                body=message.body,
                content_type=message.content_type,
                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                correlation_id=message.correlation_id,
                # No attempt header: a replayed message gets the full number of retries again.
            ),
            routing_key=self._queue_name,
        )
        if isinstance(getattr(confirmation, "delivery", None), Basic.Return):
            raise ConflictException("The inbound queue does not exist yet; start whatsapp-inbound-consumer first")
