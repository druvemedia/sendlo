"""Consumes `AutomationMatchedEvent`/`DMSentEvent`/`PublicReplySentEvent` and
turns each into durable `UsageLedger` rows — the read side `GET /usage`
(Phase 9) and admin usage screens (Phase 10) will query, never the
enforcement hot path (that's the Redis gate, called directly by the
producing services - see `sendlo_shared.usage.check_and_consume`'s
docstring). This is Phase 6/7's event-consumption job the ledger
model/repo scaffolding was built for (see `UsageLedgerRepository`'s
module docstring).

Only actually-confirmed consumption is recorded, mirroring exactly what
the Redis gate itself counts:
  - `AutomationMatchedEvent`: every non-dry-run event counts, regardless of
    what happens to it afterward (the locked "automation run" business
    definition - Phase 7) - `automation_runs` alone (no `total_of` pool).
  - `DMSentEvent`/`PublicReplySentEvent`: only `success=True` - a failed
    attempt already had its Redis reservation released (the "don't
    double-charge attempts/retries" finding), so a ledger row for a failed
    attempt would make this ledger diverge from the counters it's meant to
    mirror. Each consumes its sub-metric plus the shared `monthly_messages`
    pool together (`resolve_consumption_keys`), same pairing the gate uses.

Runs as its own process (see `__main__` below / the `usage-event-consumer`
service in docker-compose), separate from the API process (no traffic on
this service's read API yet - Phase 9).
"""

import asyncio
import contextlib
import uuid

from app.core.config import get_settings
from app.core.rabbitmq import event_consumer, rabbitmq_client
from app.db.session import database
from app.repositories.usage_ledger_repository import UsageLedgerRepository
from app.repositories.usage_period_repository import UsagePeriodRepository
from app.models.purged_subject import PurgedSubject
from app.services.usage_period_service import get_or_create_current_period
from sendlo_shared.event_bus import AutomationMatchedEvent, BaseEvent, DMSentEvent, PublicReplySentEvent
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.purged_subjects import names_a_purged_subject
from sendlo_shared.rabbitmq import (
    dead_letter_queue_arguments,
    declare_dead_letter_queue,
    get_dead_letter_queue_depth,
)
from sendlo_shared.usage import resolve_consumption_keys
from sendlo_shared.worker_shutdown import run_worker, serve_until_shutdown

logger = get_logger("usage-service.usage_event_consumer")

DEAD_LETTER_ROUTING_KEY = "usage_events.dead"


async def _record(
    *,
    user_id: str,
    event_id: str,
    metric: str,
    channel_account_id: str,
    occurred_at,
    source_event_name: str,
) -> None:
    async with database.session_scope() as session:
        # H1 (2026-11-25): an event for a user whose usage was purged by the account deletion (late, in flight or
        # replayed from the DLQ) recreates nothing — checked under the subject's shared lock, in this transaction.
        if await names_a_purged_subject(session, PurgedSubject, [user_id]):
            logger.info("usage_ledger.dropped_purged_subject", extra={"event_id": event_id, "metric": metric})
            return
        period_repo = UsagePeriodRepository(session)
        ledger_repo = UsageLedgerRepository(session)

        period = await get_or_create_current_period(period_repo, uuid.UUID(user_id))
        for key in resolve_consumption_keys(metric):
            recorded = await ledger_repo.record_if_not_duplicate(
                event_id=event_id,
                user_id=uuid.UUID(user_id),
                usage_period_id=period.id,
                metric=key,
                channel="instagram",
                channel_account_id=channel_account_id,
                occurred_at=occurred_at,
                source_event_name=source_event_name,
            )
            logger.info(
                "usage_ledger.recorded" if recorded is not None else "usage_ledger.duplicate_skipped",
                extra={"event_id": event_id, "metric": key, "user_id": user_id},
            )


async def handle_event(event: BaseEvent) -> None:
    if isinstance(event, AutomationMatchedEvent):
        if event.dry_run:
            return
        await _record(
            user_id=event.user_id,
            event_id=event.event_id,
            metric="automation_runs",
            channel_account_id=event.instagram_account_id,
            occurred_at=event.occurred_at,
            source_event_name=event.event_name,
        )
    elif isinstance(event, DMSentEvent):
        if not event.success:
            return
        await _record(
            user_id=event.user_id,
            event_id=event.event_id,
            metric="monthly_dm",
            channel_account_id=event.instagram_account_id,
            occurred_at=event.occurred_at,
            source_event_name=event.event_name,
        )
    elif isinstance(event, PublicReplySentEvent):
        if not event.success:
            return
        await _record(
            user_id=event.user_id,
            event_id=event.event_id,
            metric="monthly_comments",
            channel_account_id=event.instagram_account_id,
            occurred_at=event.occurred_at,
            source_event_name=event.event_name,
        )


async def _log_usage_events_dlq_depth(settings) -> None:
    depth = await get_dead_letter_queue_depth(rabbitmq_client, queue_name=settings.usage_events_queue)
    queue = f"{settings.usage_events_queue}.dlq"
    if depth:
        logger.warning("dlq.depth", extra={"queue": queue, "message_count": depth})
    else:
        logger.info("dlq.depth", extra={"queue": queue, "message_count": depth})


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.usage-event-consumer", settings.log_level, protect_credentials=True)

    await rabbitmq_client.connect()
    await declare_dead_letter_queue(
        rabbitmq_client, queue_name=settings.usage_events_queue, routing_key=DEAD_LETTER_ROUTING_KEY
    )

    logger.info("usage_event_consumer.started", extra={"queue": settings.usage_events_queue})
    heartbeat_task = asyncio.create_task(
        run_heartbeat(
            is_healthy=rabbitmq_client.check_connection,
            dlq_check=lambda: _log_usage_events_dlq_depth(settings),
        )
    )
    try:
        await event_consumer.consume(
            queue_name=settings.usage_events_queue,
            routing_keys=["automation.matched", "dm.sent", "public_reply.sent"],
            handler=handle_event,
            queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=DEAD_LETTER_ROUTING_KEY),
        )
        await serve_until_shutdown(rabbitmq_client)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await rabbitmq_client.close()
        await database.dispose()


if __name__ == "__main__":
    run_worker(run_forever)
