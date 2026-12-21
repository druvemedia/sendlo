"""GMB-2 compliance: the standalone Business Profile API Content-retention
worker.

Runs as its own process (`gmb-profile-retention-worker` in docker-compose),
separate from both the API container and `review_sync_worker.py` — a slow
or misbehaving sweep here must never affect OAuth connects, profile reads,
or review sync. Postgres only: no RabbitMQ, no Redis, no Google API calls.

Per tick (`run_once`), clears every `GmbLocation` row whose
`google_content_expires_at` has passed — see
`GmbLocationRepository.clear_expired_content` / `_apply_content_expiry` for
exactly which columns are cleared and why (all Business Profile API Content:
profile fields AND `google_account_resource`/`google_location_resource`;
never the OAuth connection, never `GmbBusinessContext`, never the row or its
Sendlo-user association itself). Opportunistic read-time expiry
(`GmbLocationRepository`'s `now=` parameter on reads) already guarantees no
API response is ever stale — this worker exists only to enforce the actual
storage-duration limit for rows nobody happens to read again after they
expire.

Bounded batches, one transaction per batch — same shape as
`review-service/app/workers/retention_worker.py`. A failing batch is logged
and ends that phase for the tick; the same rows are re-selected next tick
(`clear_expired_content` is idempotent — a row with no expiry timestamp is
simply not selected again).

Same `run_once` / `run_forever` shape as every other worker in this repo.
"""

import asyncio
import contextlib
import signal
from datetime import datetime, timedelta

from app.core.config import Settings, get_settings
from app.db.session import database
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_performance_repository import GmbPerformanceRepository
from sendlo_shared.health import run_heartbeat
from app.core.log_privacy import configure_gmb_logging
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.profile_retention_worker")


async def _sweep_analytics(*, settings: Settings, now: datetime) -> None:
    """Task 16: expired Google performance data and review totals. Here rather than in the performance worker, so
    stored Content still expires on time when that worker is switched off or fails."""
    try:
        async with database.session_scope() as session:
            deleted = await GmbPerformanceRepository(session).delete_expired(now=now)
            deleted["review_totals"] = await GmbLocationRepository(session).clear_expired_review_totals(
                read_before=now - timedelta(days=settings.gmb_performance_retention_days)
            )
    except Exception:  # noqa: BLE001 - retried next tick; must not stop the profile sweep
        logger.exception("gmb_profile_retention.analytics_sweep_failed")
        return
    if any(deleted.values()):
        logger.info("gmb_profile_retention.analytics_expired", extra=deleted)


async def run_once(*, settings: Settings | None = None) -> int:
    """One retention tick. Returns how many locations had their expired
    Content cleared. Split out from `run_forever` so tests can drive
    exactly one pass deterministically.
    """
    settings = settings or get_settings()
    started = utcnow()
    total_cleared = 0

    while True:
        try:
            async with database.session_scope() as session:
                cleared = await GmbLocationRepository(session).clear_expired_content(
                    now=started, limit=settings.gmb_profile_retention_batch_size
                )
        except Exception:  # noqa: BLE001 - isolate a bad batch; retried next tick
            logger.exception("gmb_profile_retention.sweep_batch_failed")
            break
        if cleared == 0:
            break
        total_cleared += cleared
        if cleared < settings.gmb_profile_retention_batch_size:
            break

    await _sweep_analytics(settings=settings, now=started)

    if total_cleared:
        logger.info(
            "gmb_profile_retention.sweep_complete",
            extra={
                "locations_cleared": total_cleared,
                "duration_ms": int((utcnow() - started).total_seconds() * 1000),
            },
        )
    return total_cleared


async def run_forever() -> None:
    settings = get_settings()
    configure_gmb_logging(f"{settings.service_name}.profile-retention-worker", settings.log_level)

    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=database.check_connection))
    logger.info(
        "gmb_profile_retention_worker.started",
        extra={
            "poll_interval": settings.gmb_profile_retention_poll_interval_seconds,
            "retention_days": settings.gmb_profile_content_retention_days,
        },
    )

    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _handle_sigterm() -> None:
        logger.info("gmb_profile_retention_worker.sigterm_received")
        shutdown.set()

    loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)

    try:
        while not shutdown.is_set():
            try:
                await run_once(settings=settings)
            except Exception:  # noqa: BLE001 - a failed tick must not kill the worker
                logger.exception("gmb_profile_retention.tick_failed")
            with contextlib.suppress(TimeoutError, asyncio.TimeoutError):  # noqa: UP041 - explicit for clarity
                await asyncio.wait_for(
                    shutdown.wait(), timeout=settings.gmb_profile_retention_poll_interval_seconds
                )
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(run_forever())
