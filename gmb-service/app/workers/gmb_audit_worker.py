"""GMB-AUDIT-1: the audit worker (`gmb-audit-worker` in docker-compose).

A periodic DB-scan worker, same design as `post_schedule_worker.py`: NO
RabbitMQ, a bounded scan, a concurrency semaphore, one DB session per audit, a
SIGTERM trap, its own process so slow Google/AI calls never affect the API or
any other worker. Every claim is a conditional UPDATE, so more than one replica
is safe. Per pass (`run_once`):

  1. retention   — clear expired evidence tiers; delete expired result rows;
                   delete expired Action Center items (GMB-AUDIT-5);
  2. schedules   — GMB-AUDIT-5, only when GMB_AUDIT_SCHEDULES_ENABLED: queue
                   one audit per due recurring-schedule slot (row-locked,
                   slot-unique — see `gmb_audit_schedule_service`);
  3. stale       — runs abandoned by a dead worker (claim older than the TTL)
                   are re-queued, or failed once their attempts are used up;
  4. queued      — QUEUED audits, oldest first, run with bounded concurrency;
  5. follow-up   — GMB-AUDIT-5: each terminal audit, exactly once (claimed via
                   `followup_at`): Action Center sync + schedule bookkeeping.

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
from app.repositories.gmb_audit_action_repository import GmbAuditActionRepository
from app.repositories.gmb_audit_schedule_repository import GmbAuditScheduleRepository
from app.repositories.gmb_audit_repository import GmbAuditRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_owner_service_repository import GmbOwnerServiceRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.audit.ai import AuditAnalyzer
from app.services.audit.collector import AuditCollector
from app.services.gmb_audit_action_service import sync_actions_for_audit
from app.services.gmb_audit_schedule_service import record_scheduled_outcome, trigger_due_schedule
from app.services.gmb_audit_service import GmbAuditRunner
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.health import run_heartbeat
from app.core.log_privacy import configure_gmb_logging
from app.core.account_restriction import owner_allows, restricted_scope
from app.models.gmb_audit import GmbAudit
from app.models.gmb_audit_schedule import GmbAuditSchedule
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
    # H1 / M-2: fresh owner check immediately before the audit's Google reads and AI calls (audit stays QUEUED).
    if not await owner_allows(GmbAudit, audit_id, log_prefix="gmb_audit"):
        return "deferred_restricted"
    async with database.session_scope() as session:
        return await build_runner(session, settings, **deps).run(audit_id)


async def run_retention(*, settings: Settings) -> tuple[int, int]:
    async with database.session_scope() as session:
        repo = GmbAuditRepository(session)
        cleared = await repo.clear_expired_evidence()
        deleted = await repo.delete_expired_results()
        actions_deleted = await GmbAuditActionRepository(session).delete_expired()
    if cleared or deleted or actions_deleted:
        logger.info("gmb_audit.retention", extra={"evidence_cleared": cleared, "results_deleted": deleted,
                                                  "actions_deleted": actions_deleted})
    return cleared, deleted


async def run_schedules(*, settings: Settings) -> int:
    """GMB-AUDIT-5: queue audits for due recurring schedules (one transaction per schedule)."""
    if not settings.gmb_audit_schedules_enabled:
        return 0
    async with database.session_scope() as session:
        # H1 / M-2: no new audit is queued for a restricted owner; unknown state -> nothing triggered this pass.
        scope = await restricted_scope(session)
        if scope is None:
            logger.warning("gmb_audit_schedule.deferred_restriction_unknown")
            return 0
        due = await GmbAuditScheduleRepository(session).list_due(
            limit=settings.gmb_audit_schedule_batch_size, exclude_location_ids=scope
        )
    triggered = 0
    for schedule_id in due:
        if not await owner_allows(GmbAuditSchedule, schedule_id, log_prefix="gmb_audit_schedule"):
            continue  # stays due; reconsidered next pass
        try:
            async with database.session_scope() as session:
                outcome = await trigger_due_schedule(session, settings, schedule_id)
            triggered += outcome != "not_due"
        except Exception:  # noqa: BLE001 - one bad schedule must not stop the others
            logger.exception("gmb_audit_schedule.trigger_failed", extra={"schedule_id": str(schedule_id)})
    # Only real work counts: a schedule that keeps failing must not keep the loop from sleeping.
    return triggered


async def run_followups(*, settings: Settings) -> int:
    """GMB-AUDIT-5: Action Center sync + schedule bookkeeping, once per terminal audit (oldest first)."""
    async with database.session_scope() as session:
        # H1 / M-2: follow-ups write Action Center rows for the owner — none for a restricted one.
        scope = await restricted_scope(session)
        if scope is None:
            logger.warning("gmb_audit.followups_deferred_restriction_unknown")
            return 0
        pending = await GmbAuditRepository(session).list_followup_pending(
            limit=settings.gmb_audit_followup_batch_size, exclude_location_ids=scope
        )
    done = 0
    for audit_id in pending:
        if not await owner_allows(GmbAudit, audit_id, log_prefix="gmb_audit_followup"):
            continue
        try:
            async with database.session_scope() as session:
                audit = await GmbAuditRepository(session).claim_followup(audit_id)
                if audit is None:
                    continue  # another worker did it
                counts = await sync_actions_for_audit(GmbAuditActionRepository(session), audit)
                schedule_outcome = await record_scheduled_outcome(session, settings, audit)
            done += 1
            logger.info("gmb_audit.followup", extra={"audit_id": str(audit_id), "status": audit.status,
                                                     "schedule_outcome": schedule_outcome, **counts})
        except Exception:  # noqa: BLE001 - rolled back; retried next pass
            logger.exception("gmb_audit.followup_failed", extra={"audit_id": str(audit_id)})
    return done


async def run_once(*, settings: Settings | None = None, **deps) -> int:
    """One pass. Returns how many audits were attempted plus stale runs
    handled — 0 means nothing to do (the loop then sleeps)."""
    settings = settings or get_settings()
    await run_retention(settings=settings)
    handled = await run_schedules(settings=settings)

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
        # H1 / M-2: restricted owners' audits never take batch slots; unknown state -> none run this pass.
        scope = await restricted_scope(session)
        if scope is None:
            logger.warning("gmb_audit.runs_deferred_restriction_unknown")
            queued = []
        else:
            queued = await GmbAuditRepository(session).list_queued(
                limit=settings.gmb_audit_batch_size, exclude_location_ids=scope
            )
    if not queued:
        return handled + await run_followups(settings=settings)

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
    return handled + len(queued) + await run_followups(settings=settings)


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
            "schedules_enabled": settings.gmb_audit_schedules_enabled,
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
