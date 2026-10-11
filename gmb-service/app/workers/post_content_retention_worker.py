"""GMB-7 compliance: the standalone Local Post Content-retention worker.

Runs as its own process (`gmb-post-retention-worker` in docker-compose),
separate from the API container and every other worker in this repo — a
slow or misbehaving sweep here must never affect OAuth connects, review
sync, profile sync, or post publishing. Postgres only: no RabbitMQ, no
Redis, no Google API calls.

Closes the gap the GMB-7 audit identified: `GmbPostGenerationAttemptRepository
.clear_expired_content` already existed (GMB-6) but was never wired into a
worker, so a published post nobody ever reads again after its
`google_post_content_expires_at` passes kept its `google_post_resource_id`
indefinitely — unlike `GmbLocation`, which already has both the
opportunistic (read-time) AND periodic (this worker's counterpart,
`profile_retention_worker.py`) clearing paths active.

Per tick (`run_once`), clears every `GmbPostGenerationAttempt` row whose
`google_post_content_expires_at` has passed — see
`GmbPostGenerationAttemptRepository.clear_expired_content` /
`_apply_content_expiry` for exactly which column is cleared and why (ONLY
`google_post_resource_id`, the one Google-returned field this row stores —
never `title`/`body`/`cta_text`/`workflow_status`/`approved_*`/`edited_*`/
timestamps/the row itself, none of which are Google-derived Content; see
that model's own docstring). Opportunistic read-time expiry
(`GmbPostGenerationAttemptRepository.get_owned_by_user`'s `now=` parameter)
already guarantees no API response ever presents expired Content as
current — this worker exists only to enforce the actual storage-duration
limit for rows nobody happens to read again after they expire.

Bounded batches, one transaction per batch — identical shape to
`profile_retention_worker.py` (itself mirroring
`review-service/app/workers/retention_worker.py`). A failing batch is
logged and ends that phase for the tick; the same rows are re-selected
next tick (`clear_expired_content` is idempotent — a row with no expiry
timestamp, or an already-cleared one, is simply not selected again).

Same `run_once` / `run_forever` shape as every other worker in this repo.
"""

import asyncio
import contextlib
import signal
from datetime import timedelta

from app.core.config import Settings, get_settings
from app.db.session import database
from app.repositories.gmb_post_generation_attempt_repository import (
    GmbPostGenerationAttemptRepository,
)
from app.repositories.gmb_post_google_action_repository import GmbPostGoogleActionRepository
from sendlo_shared.health import run_heartbeat
from app.core.log_privacy import configure_gmb_logging
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.post_content_retention_worker")


async def run_once(*, settings: Settings | None = None) -> int:
    """One retention tick. Returns how many posts had their expired
    Content cleared. Split out from `run_forever` so tests can drive
    exactly one pass deterministically.
    """
    settings = settings or get_settings()
    started = utcnow()
    total_cleared = 0

    while True:
        try:
            async with database.session_scope() as session:
                cleared = await GmbPostGenerationAttemptRepository(session).clear_expired_content(
                    now=started, limit=settings.gmb_post_retention_batch_size
                )
        except Exception:  # noqa: BLE001 - isolate a bad batch; retried next tick
            logger.exception("gmb_post_retention.sweep_batch_failed")
            break
        if cleared == 0:
            break
        total_cleared += cleared
        if cleared < settings.gmb_post_retention_batch_size:
            break

    # GMB-12H-1: the audit trail's copy of the Google resource id expires with
    # the post's own (same policy); one idempotent bulk update.
    try:
        async with database.session_scope() as session:
            audit_cleared = await GmbPostGoogleActionRepository(session).clear_expired_content(now=started)
        if audit_cleared:
            logger.info("gmb_post_retention.audit_ids_cleared", extra={"rows_cleared": audit_cleared})
    except Exception:  # noqa: BLE001 - retried next tick
        logger.exception("gmb_post_retention.audit_sweep_failed")

    if total_cleared:
        logger.info(
            "gmb_post_retention.sweep_complete",
            extra={
                "posts_cleared": total_cleared,
                "duration_ms": int((utcnow() - started).total_seconds() * 1000),
            },
        )
    return total_cleared


async def run_image_sweep_once(*, settings: Settings | None = None, store=None) -> int:
    """GMB-10D: object-storage lifecycle for generated thumbnails. Deletes the
    stored object of every image older than `GMB_POST_IMAGE_RETENTION_DAYS`
    (and of a stale `PENDING` one — a crash between upload and the DB update),
    then marks the row `EXPIRED`. Independent of the Google-Content sweep
    above: thumbnails are Sendlo-generated, not Google Content. Bounded
    batches, one transaction per batch; the storage client is only built when
    there is actually something to delete. Object deletion is best-effort
    (the shared wrapper never raises), and deleting an already-absent object
    is a no-op, so a partial failure is simply retried cleanly next tick.
    Returns how many images were expired."""
    settings = settings or get_settings()
    cutoff = utcnow() - timedelta(days=settings.gmb_post_image_retention_days)
    total = 0
    while True:
        try:
            async with database.session_scope() as session:
                repo = GmbPostGenerationAttemptRepository(session)
                rows = await repo.list_expired_images(
                    cutoff=cutoff, limit=settings.gmb_post_retention_batch_size
                )
                if not rows:
                    break
                if store is None:
                    from app.services.image.image_storage import MinioPostImageStore

                    store = MinioPostImageStore(settings)
                for row in rows:
                    abandoned = row.image_status == "PENDING"
                    await store.delete(key=row.image_object_key or store.key_for(row.id))
                    await repo.mark_image_expired(row, abandoned=abandoned)
                total += len(rows)
        except Exception:  # noqa: BLE001 - isolate a bad batch; retried next tick
            logger.exception("gmb_post_image_retention.sweep_batch_failed")
            break
        if len(rows) < settings.gmb_post_retention_batch_size:
            break
    if total:
        logger.info("gmb_post_image_retention.sweep_complete", extra={"images_expired": total})
    return total


async def run_forever() -> None:
    settings = get_settings()
    configure_gmb_logging(f"{settings.service_name}.post-retention-worker", settings.log_level)

    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=database.check_connection))
    logger.info(
        "gmb_post_retention_worker.started",
        extra={
            "poll_interval": settings.gmb_post_retention_poll_interval_seconds,
            "retention_days": settings.gmb_post_content_retention_days,
        },
    )

    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _handle_sigterm() -> None:
        logger.info("gmb_post_retention_worker.sigterm_received")
        shutdown.set()

    loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)

    try:
        while not shutdown.is_set():
            try:
                await run_once(settings=settings)
                await run_image_sweep_once(settings=settings)
            except Exception:  # noqa: BLE001 - a failed tick must not kill the worker
                logger.exception("gmb_post_retention.tick_failed")
            with contextlib.suppress(TimeoutError, asyncio.TimeoutError):  # noqa: UP041 - explicit for clarity
                await asyncio.wait_for(
                    shutdown.wait(), timeout=settings.gmb_post_retention_poll_interval_seconds
                )
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(run_forever())
