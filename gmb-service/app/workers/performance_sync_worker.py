"""Task 16: keeps the Google performance data of every enabled, connected location fresh, about once a day.

Schedules and fans out only; what one sync does, and what happens when it fails, is in
`app/services/performance_sync_service.py`. Postgres and Google, no RabbitMQ. Never writes to Google.

Does nothing while `GMB_ANALYTICS_ENABLED` is off. Expired rows are deleted by `profile_retention_worker`, so storage
limits hold whether or not this worker runs. Safe to run more than one replica: every location is claimed first.
"""

import asyncio
import contextlib
import signal
import uuid

from app.core.account_restriction import owner_allows, restricted_scope
from app.core.config import Settings, get_settings
from app.core.google_client import google_client
from app.core.log_privacy import configure_gmb_logging
from app.db.session import database
from app.models.gmb_location import GmbLocation
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_performance_repository import GmbPerformanceRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.oauth_service import GmbOAuthService
from app.services.performance_sync_service import PerformanceSyncService
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.performance_sync_worker")


async def _sync_one(location_id: uuid.UUID, claim_token: uuid.UUID, *, settings: Settings) -> None:
    if not await owner_allows(GmbLocation, location_id, log_prefix="gmb_performance_sync"):
        async with database.session_scope() as session:
            await GmbPerformanceRepository(session).finish(location_id, claim_token=claim_token)
        return
    async with database.session_scope() as session:
        oauth_service = GmbOAuthService(
            settings=settings, oauth_state_repo=OAuthStateRepository(session),
            gmb_account_repo=GmbAccountRepository(session), google_client=google_client,
        )
        await PerformanceSyncService(
            session=session, settings=settings, google_client=google_client, oauth_service=oauth_service,
        ).sync(location_id, claim_token=claim_token)


async def run_once(*, settings: Settings | None = None) -> int:
    """One batch of due locations. Returns how many were claimed."""
    settings = settings or get_settings()
    if not settings.gmb_analytics_enabled:
        return 0
    async with database.session_scope() as session:
        scope = await restricted_scope(session)
        if scope is None:
            logger.warning("gmb_performance_sync.deferred_restriction_unknown")
            return 0
        claimed = await GmbPerformanceRepository(session).claim_due(
            now=utcnow(), limit=settings.gmb_performance_batch_size,
            ttl_seconds=settings.gmb_performance_claim_ttl_seconds, exclude_location_ids=scope,
        )
    semaphore = asyncio.Semaphore(settings.gmb_performance_concurrency)

    async def bounded(location_id: uuid.UUID, claim_token: uuid.UUID) -> None:
        async with semaphore:
            await _sync_one(location_id, claim_token, settings=settings)

    results = await asyncio.gather(*(bounded(*item) for item in claimed), return_exceptions=True)
    for (location_id, _), result in zip(claimed, results):
        if isinstance(result, BaseException):
            # The claim runs out by itself, which also spaces out the attempts of a location that keeps failing here.
            logger.error("gmb_performance_sync.crashed", extra={"gmb_location_id": str(location_id)}, exc_info=result)
    return len(claimed)


async def run_forever() -> None:
    settings = get_settings()
    configure_gmb_logging(f"{settings.service_name}.performance-sync-worker", settings.log_level)
    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=database.check_connection))
    logger.info("gmb_performance_sync_worker.started", extra={"enabled": settings.gmb_analytics_enabled})

    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _handle_sigterm() -> None:
        logger.info("gmb_performance_sync_worker.sigterm_received")
        shutdown.set()

    loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)
    try:
        while not shutdown.is_set():
            claimed = 0
            try:
                claimed = await run_once(settings=settings)
            except Exception:  # noqa: BLE001 - a failed pass must not kill the worker
                logger.exception("gmb_performance_sync.pass_failed")
            if not claimed:
                with contextlib.suppress(TimeoutError, asyncio.TimeoutError):  # noqa: UP041 - explicit for clarity
                    await asyncio.wait_for(shutdown.wait(), timeout=settings.gmb_performance_poll_interval_seconds)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await google_client.close()
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(run_forever())
