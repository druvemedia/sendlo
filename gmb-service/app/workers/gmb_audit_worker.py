"""GMB-AUDIT-1: the audit worker (`gmb-audit-worker` in docker-compose).

A periodic DB-scan worker, same design as `post_schedule_worker.py`: NO
RabbitMQ, a bounded scan, a concurrency semaphore, one DB session per audit, a
SIGTERM trap, its own process so slow Google/AI calls never affect the API or
any other worker. Every claim is a conditional UPDATE, so more than one replica
is safe. Per pass (`run_once`):

  1. retention   — clear expired evidence tiers; delete expired result rows;
  2. stale       — runs abandoned by a dead worker (claim older than the TTL)
                   are re-queued, or failed once their attempts are used up;
  3. queued      — QUEUED audits, oldest first, run with bounded concurrency.

It never writes to Google: the collector only reads (boundary-tested).
"""

import asyncio
import contextlib
import signal
import uuid
from datetime import datetime, timedelta, timezone

from app.core.config import Settings, get_settings
from app.core.google_client import google_client
from app.db.session import database
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_audit_repository import GmbAuditRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_owner_service_repository import GmbOwnerServiceRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.audit.ai import AuditAnalyzer
from app.services.audit.collector import AuditCollector
from app.services.gmb_audit_service import GmbAuditRunner
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.health import run_heartbeat
from app.core.log_privacy import configure_gmb_logging
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.audit_worker")


def build_runner(session, settings: Settings, *, google=None, analyzer: AuditAnalyzer | None = None) -> GmbAuditRunner:
    """One service graph per DB session. `google`/`analyzer` are injectable
    for tests; defaults are the process-wide Google client and the real AI."""
    google = google or google_client
    account_repo = GmbAccountRepository(session)
    oauth_service = GmbOAuthService(
        settings=settings,
        oauth_state_repo=OAuthStateRepository(session),
        gmb_account_repo=account_repo,
        google_client=google,
    )
    collector = AuditCollector(
        settings=settings,
        google_client=google,
        oauth_service=oauth_service,
        context_repo=BusinessContextRepository(session),
        owner_service_repo=GmbOwnerServiceRepository(session),
    )
    return GmbAuditRunner(
        db=session,
        settings=settings,
        audit_repo=GmbAuditRepository(session),
        location_repo=GmbLocationRepository(session),
        account_repo=account_repo,
        collector=collector,
        analyzer=analyzer or AuditAnalyzer(settings=settings),
    )


async def _run_one(audit_id: uuid.UUID, *, settings: Settings, **deps) -> str:
    async with database.session_scope() as session:
        return await build_runner(session, settings, **deps).run(audit_id)


async def run_retention(*, settings: Settings) -> tuple[int, int]:
    async with database.session_scope() as session:
        repo = GmbAuditRepository(session)
        cleared = await repo.clear_expired_evidence()
        deleted = await repo.delete_expired_results()
    if cleared or deleted:
        logger.info("gmb_audit.retention", extra={"evidence_cleared": cleared, "results_deleted": deleted})
    return cleared, deleted


async def run_once(*, settings: Settings | None = None, **deps) -> int:
    """One pass. Returns how many audits were attempted plus stale runs
    handled — 0 means nothing to do (the loop then sleeps)."""
    settings = settings or get_settings()
    await run_retention(settings=settings)

    handled = 0
    async with database.session_scope() as session:
        repo = GmbAuditRepository(session)
        stale = await repo.list_stale(ttl=timedelta(seconds=settings.gmb_audit_claim_ttl_seconds), limit=settings.gmb_audit_batch_size)
        for audit_id, token in stale:
            outcome = await repo.takeover_stale(
                audit_id,
                old_token=token,
                ttl=timedelta(seconds=settings.gmb_audit_claim_ttl_seconds),
                max_attempts=settings.gmb_audit_max_attempts,
                result_expires_at=datetime.now(timezone.utc) + timedelta(days=settings.gmb_audit_result_retention_days),
            )
            logger.info("gmb_audit.stale_run", extra={"audit_id": str(audit_id), "outcome": outcome})
            handled += 1
    async with database.session_scope() as session:
        queued = await GmbAuditRepository(session).list_queued(limit=settings.gmb_audit_batch_size)
    if not queued:
        return handled

    semaphore = asyncio.Semaphore(settings.gmb_audit_concurrency)

    async def _bounded(audit_id):
        async with semaphore:
            return await _run_one(audit_id, settings=settings, **deps)

    results = await asyncio.gather(*(_bounded(a) for a in queued), return_exceptions=True)
    for audit_id, result in zip(queued, results):
        if isinstance(result, BaseException):
            logger.exception("gmb_audit.item_crashed", extra={"audit_id": str(audit_id)}, exc_info=result)
        else:
            logger.info("gmb_audit.item_processed", extra={"audit_id": str(audit_id), "outcome": result})
    return handled + len(queued)


async def run_forever() -> None:
    settings = get_settings()
    configure_gmb_logging(f"{settings.service_name}.audit-worker", settings.log_level)
    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=database.check_connection))
    logger.info(
        "gmb_audit_worker.started",
        extra={
            "poll_interval_seconds": settings.gmb_audit_poll_interval_seconds,
            "batch_size": settings.gmb_audit_batch_size,
            "concurrency": settings.gmb_audit_concurrency,
            "claim_ttl_seconds": settings.gmb_audit_claim_ttl_seconds,
            "performance_enabled": settings.gmb_audit_performance_enabled,
            "ai_provider": settings.gmb_audit_ai_provider,
        },
    )
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _handle_sigterm() -> None:
        logger.info("gmb_audit_worker.sigterm_received")
        shutdown.set()

    loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)
    try:
        while not shutdown.is_set():
            try:
                processed = await run_once(settings=settings)
            except Exception:  # noqa: BLE001 - one bad pass must not kill the worker
                logger.exception("gmb_audit_worker.pass_failed")
                processed = 0
            if processed == 0:
                with contextlib.suppress(TimeoutError, asyncio.TimeoutError):  # noqa: UP041
                    await asyncio.wait_for(shutdown.wait(), timeout=settings.gmb_audit_poll_interval_seconds)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await google_client.close()
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(run_forever())
