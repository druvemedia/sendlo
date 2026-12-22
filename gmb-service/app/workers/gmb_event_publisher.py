"""`gmb-event-publisher` (Unified Notifications Phase 1): the only process that turns a stored
`gmb.gmb_event_outbox` row into a published event on `sendlo.events`.

Same shape as review-service's `review_event_publisher`. Per due PENDING row (locked with SKIP
LOCKED, so a second publisher never sends the same row):

1. Rebuild the typed event from `EVENT_REGISTRY[row.event_name]`. A row that does not
   deserialize can never publish: FAILED at once.
2. Publish it, keeping the stored `event_id` (consumers dedupe on it). A publish error schedules
   a retry with capped exponential backoff; after `GMB_EVENT_OUTBOX_MAX_PUBLISH_ATTEMPTS` the row
   is FAILED.
3. On success, PUBLISHED.

Each pass also deletes PUBLISHED rows older than `GMB_EVENT_OUTBOX_RETENTION_DAYS`.

It only publishes rows written by other processes, which already checked the owner's account
restriction state before doing the work the row announces; it does no gated work itself.
"""

import asyncio
import contextlib
import signal
from datetime import timedelta

from app.core.config import Settings, get_settings
from app.core.log_privacy import configure_gmb_logging
from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.db.session import database
from app.models.gmb_event_outbox import GmbEventOutbox
from app.repositories.gmb_event_outbox_repository import GmbEventOutboxRepository
from sendlo_shared.event_bus import EVENT_REGISTRY
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import capped_exponential_backoff_seconds, utcnow

logger = get_logger("gmb-service.gmb_event_publisher")

_PRUNE_BATCH = 500


async def _process_row(row: GmbEventOutbox, *, repo: GmbEventOutboxRepository, settings: Settings) -> None:
    log_ctx = {"outbox_id": str(row.id), "event_name": row.event_name}
    event_cls = EVENT_REGISTRY.get(row.event_name)
    if event_cls is None:
        await repo.mark_failed(row, error=f"unknown event_name {row.event_name!r}")
        logger.error("gmb_event_outbox.unknown_event", extra=log_ctx)
        return
    try:
        event = event_cls.model_validate(row.payload)
    except Exception as exc:  # noqa: BLE001 - a bad payload never becomes valid
        await repo.mark_failed(row, error=f"deserialize failed: {type(exc).__name__}")
        logger.error("gmb_event_outbox.deserialize_failed", extra=log_ctx)
        return

    try:
        await event_publisher.publish(event)
    except Exception as exc:  # noqa: BLE001 - record any publish failure
        attempt = row.publish_attempts + 1
        error = f"{type(exc).__name__}: {exc}"
        if attempt >= settings.gmb_event_outbox_max_publish_attempts:
            await repo.mark_failed(row, error=error)
            logger.error("gmb_event_outbox.failed_permanently", extra={**log_ctx, "attempts": attempt})
            return
        delay = capped_exponential_backoff_seconds(attempt)
        await repo.schedule_retry(row, error=error, next_retry_at=utcnow() + timedelta(seconds=delay))
        logger.warning("gmb_event_outbox.retry_scheduled", extra={**log_ctx, "attempt": attempt, "retry_in_seconds": delay})
        return

    await repo.mark_published(row, now=utcnow())
    logger.info("gmb_event_outbox.published", extra={**log_ctx, "event_id": event.event_id})


async def run_once(*, settings: Settings | None = None) -> int:
    """One batch of due rows, then one prune batch. Returns how many rows were attempted."""
    settings = settings or get_settings()
    async with database.session_scope() as session:
        repo = GmbEventOutboxRepository(session)
        due = await repo.list_due(limit=settings.gmb_event_outbox_batch_size, now=utcnow())
        for row in due:
            await _process_row(row, repo=repo, settings=settings)
    async with database.session_scope() as session:
        pruned = await GmbEventOutboxRepository(session).prune_published(
            before=utcnow() - timedelta(days=settings.gmb_event_outbox_retention_days), limit=_PRUNE_BATCH
        )
    if pruned:
        logger.info("gmb_event_outbox.pruned", extra={"count": pruned})
    return len(due)


async def run_forever() -> None:
    settings = get_settings()
    configure_gmb_logging(f"{settings.service_name}.gmb-event-publisher", settings.log_level)

    await rabbitmq_client.connect()
    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=rabbitmq_client.check_connection))
    logger.info(
        "gmb_event_publisher.started",
        extra={"poll_interval_seconds": settings.gmb_event_outbox_poll_interval_seconds},
    )

    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _handle_sigterm() -> None:
        logger.info("gmb_event_publisher.sigterm_received")
        shutdown.set()

    loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)

    try:
        while not shutdown.is_set():
            try:
                processed = await run_once(settings=settings)
            except Exception:  # noqa: BLE001 - a failed pass must not kill the worker
                logger.exception("gmb_event_publisher.pass_failed")
                processed = 0
            if processed == 0:
                with contextlib.suppress(TimeoutError, asyncio.TimeoutError):  # noqa: UP041
                    await asyncio.wait_for(shutdown.wait(), timeout=settings.gmb_event_outbox_poll_interval_seconds)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await rabbitmq_client.close()
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(run_forever())
