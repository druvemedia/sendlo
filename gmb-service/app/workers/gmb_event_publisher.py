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

Phase 1.1: the publisher also keeps a status record (last successful / failed pass, last publish
success / error, exception class names only) and writes it to Redis from a side task, for
`app/services/gmb_event_outbox_monitor.py`. That is observation only: it runs after delivery, does
no I/O on the delivery path, and a failure there never stops or changes delivery.

It only publishes rows written by other processes, which already checked the owner's account
restriction state before doing the work the row announces; it does no gated work itself.
"""

import asyncio
import contextlib
import signal
from datetime import timedelta

from app.core.config import Settings, get_settings
from app.core.log_privacy import configure_gmb_logging, redact_google
from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.models.gmb_event_outbox import GmbEventOutbox
from app.repositories.gmb_event_outbox_repository import GmbEventOutboxRepository
from app.services.gmb_event_outbox_monitor import (
    OUTCOME_FAILED,
    OUTCOME_INVALID,
    OUTCOME_PUBLISHED,
    OUTCOME_RETRY_SCHEDULED,
    PublisherStatusTracker,
    run_status_reporter,
)
from sendlo_shared.event_bus import EVENT_REGISTRY
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import get_logger
from sendlo_shared.logging.privacy import stored_error_text
from sendlo_shared.utils import capped_exponential_backoff_seconds, utcnow

logger = get_logger("gmb-service.gmb_event_publisher")

_PRUNE_BATCH = 500


async def _process_row(
    row: GmbEventOutbox, *, repo: GmbEventOutboxRepository, settings: Settings
) -> tuple[str, str | None]:
    """Returns the outcome and, for a publish error, the exception's class name (for the status
    record only; delivery does not look at it)."""
    log_ctx = {"outbox_id": str(row.id), "event_name": row.event_name}
    event_cls = EVENT_REGISTRY.get(row.event_name)
    if event_cls is None:
        await repo.mark_failed(row, error=f"unknown event_name {row.event_name!r}")
        logger.error("gmb_event_outbox.unknown_event", extra=log_ctx)
        return OUTCOME_INVALID, None
    try:
        event = event_cls.model_validate(row.payload)
    except Exception as exc:  # noqa: BLE001 - a bad payload never becomes valid
        await repo.mark_failed(row, error=f"deserialize failed: {type(exc).__name__}")
        logger.error("gmb_event_outbox.deserialize_failed", extra=log_ctx)
        return OUTCOME_INVALID, None

    try:
        await event_publisher.publish(event)
    except Exception as exc:  # noqa: BLE001 - record any publish failure
        attempt = row.publish_attempts + 1
        error = redact_google(stored_error_text(exc))
        if attempt >= settings.gmb_event_outbox_max_publish_attempts:
            await repo.mark_failed(row, error=error)
            logger.error("gmb_event_outbox.failed_permanently", extra={**log_ctx, "attempts": attempt})
            return OUTCOME_FAILED, type(exc).__name__
        delay = capped_exponential_backoff_seconds(attempt)
        await repo.schedule_retry(row, error=error, next_retry_at=utcnow() + timedelta(seconds=delay))
        logger.warning("gmb_event_outbox.retry_scheduled", extra={**log_ctx, "attempt": attempt, "retry_in_seconds": delay})
        return OUTCOME_RETRY_SCHEDULED, type(exc).__name__

    await repo.mark_published(row, now=utcnow())
    logger.info("gmb_event_outbox.published", extra={**log_ctx, "event_id": event.event_id})
    return OUTCOME_PUBLISHED, None


async def run_once(*, settings: Settings | None = None, tracker: PublisherStatusTracker | None = None) -> int:
    """One batch of due rows, then one prune batch. Returns how many rows were attempted.

    `tracker`, if given, hears each row's outcome once the batch has committed (an outcome whose
    transaction rolled back is not reported)."""
    settings = settings or get_settings()
    outcomes: list[tuple[str, str | None]] = []
    async with database.session_scope() as session:
        repo = GmbEventOutboxRepository(session)
        due = await repo.list_due(limit=settings.gmb_event_outbox_batch_size, now=utcnow())
        for row in due:
            outcomes.append(await _process_row(row, repo=repo, settings=settings))
    if tracker is not None:
        with contextlib.suppress(Exception):  # monitoring must never fail a delivered batch
            committed_at = utcnow()
            for outcome, error_type in outcomes:
                tracker.record_outcome(outcome, at=committed_at, error_type=error_type)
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

    tracker = PublisherStatusTracker(started_at=utcnow())
    status_task = asyncio.create_task(
        run_status_reporter(
            redis_client, tracker, interval_seconds=settings.gmb_event_publisher_status_interval_seconds
        )
    )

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
                processed = await run_once(settings=settings, tracker=tracker)
                tracker.record_pass(at=utcnow())
            except Exception as exc:  # noqa: BLE001 - a failed pass must not kill the worker
                logger.exception("gmb_event_publisher.pass_failed")
                tracker.record_pass_error(exc, at=utcnow())
                processed = 0
            if processed == 0:
                with contextlib.suppress(TimeoutError, asyncio.TimeoutError):  # noqa: UP041
                    await asyncio.wait_for(shutdown.wait(), timeout=settings.gmb_event_outbox_poll_interval_seconds)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        heartbeat_task.cancel()
        status_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await status_task
        await rabbitmq_client.close()
        with contextlib.suppress(Exception):
            await redis_client.close()
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(run_forever())
