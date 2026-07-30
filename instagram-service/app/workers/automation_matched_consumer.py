"""Consumes `AutomationMatchedEvent` from RabbitMQ and durably records the
intent to deliver a DM — nothing more. Deliberately does NOT call Meta or
check rate limits/eligibility here: those are time-sensitive and belong in
`dm_delivery_worker`'s poll loop, which re-checks them at the actual moment
of send, not at intake time (see `EligibilityChecker`'s docstring for why).

This mirrors why webhook-service's ingestion (fast, durable, dumb) is a
separate concern from its outbox worker (does the actual work) — the same
split, one level further down the pipeline.

Runs as its own process (see `__main__` below / the
`automation-matched-consumer` service in docker-compose).
"""

import asyncio
import contextlib
import uuid

from app.core.config import get_settings
from app.core.rabbitmq import event_consumer, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.repositories.message_delivery_repository import MessageDeliveryRepository
from sendlo_shared.event_bus import AutomationMatchedEvent, BaseEvent
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.rabbitmq import dead_letter_queue_arguments, declare_dead_letter_queue

logger = get_logger("instagram-service.automation_matched_consumer")

DEAD_LETTER_ROUTING_KEY = "automation.matched.dead"


async def handle_automation_matched(event: BaseEvent) -> None:
    assert isinstance(event, AutomationMatchedEvent)

    if event.dry_run:
        # Should never actually arrive on the wire (automation-service
        # doesn't publish dry-run matches) — defensive, not load-bearing.
        logger.info("delivery.skipped_dry_run", extra={"event_id": event.event_id})
        return

    async with database.session_scope() as session:
        repo = MessageDeliveryRepository(session)
        delivery = await repo.create_if_not_duplicate(
            event_id=event.event_id,
            automation_id=uuid.UUID(event.automation_id),
            user_id=uuid.UUID(event.user_id),
            instagram_account_id=uuid.UUID(event.instagram_account_id),
            recipient_id=event.recipient_id,
            comment_id=event.comment_id,
            matched_keyword=event.matched_keyword,
            message=event.message,
            link=event.link,
            comment_created_at=event.comment_created_at,
        )
        if delivery is None:
            logger.info("delivery.duplicate_skipped", extra={"event_id": event.event_id})
        else:
            logger.info(
                "delivery.intake_recorded",
                extra={"event_id": event.event_id, "delivery_id": str(delivery.id)},
            )


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.automation-matched-consumer", settings.log_level)

    await rabbitmq_client.connect()
    await declare_dead_letter_queue(
        rabbitmq_client,
        queue_name=settings.automation_matched_queue,
        routing_key=DEAD_LETTER_ROUTING_KEY,
    )

    logger.info("automation_matched_consumer.started", extra={"queue": settings.automation_matched_queue})
    heartbeat_task = asyncio.create_task(run_heartbeat())
    try:
        await event_consumer.consume(
            queue_name=settings.automation_matched_queue,
            routing_keys=["automation.matched"],
            handler=handle_automation_matched,
            queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=DEAD_LETTER_ROUTING_KEY),
        )
        await asyncio.Event().wait()
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await rabbitmq_client.close()
        await redis_client.close()
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(run_forever())
