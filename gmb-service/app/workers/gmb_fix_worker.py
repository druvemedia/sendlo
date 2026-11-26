"""GMB-AUTOFIX-P2: the fix worker (`gmb-fix-worker` in docker-compose).

A periodic DB-scan worker, same design as `gmb_audit_worker.py`: NO RabbitMQ, bounded batches, one DB session
per fix, a SIGTERM trap, its own process. Claims are row-locked (`SKIP LOCKED`) and token-checked, so more than
one replica is safe. Per pass (`run_once`):

  1. sweeps (ALWAYS, flag on or off; no Google call): proposal expiry, interrupted generations, dead leases,
     content clearing (<= 30 days), metadata deletion (12 months);
  2. only when GMB_FIX_ENABLED: re-audit enqueue for applied fixes, scheduling of approved services fixes (P3.6;
     also needs GMB_SERVICES_FIX_ENABLED), execution of due APPROVED fixes, and read-only reconciliation of
     UNKNOWN / ACCEPTED_PENDING_GOOGLE fixes of the enabled kinds.

A reconciliation that raises unexpectedly is logged (`gmb_fix.reconcile_crashed`) and its next read is pushed back
exponentially (`reconcile_crashed` event; 5 min doubling to 6 h), so it can neither keep the worker from sleeping
nor hold the head of the queue (P3.7.1).

All Google logic lives in `app/services/fix/executor.py`.
"""

import asyncio
import contextlib
import signal

from app.core.account_restriction import restriction_gate
from app.core.config import Settings, get_settings
from app.core.google_client import google_client
from app.core.log_privacy import configure_gmb_logging
from app.core.redis import redis_client
from app.db.session import database
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_audit_fix_repository import GmbAuditFixRepository
from app.repositories.gmb_audit_repository import GmbAuditRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_owner_service_repository import GmbOwnerServiceRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.fix.executor import FixExecutor
from app.services.fix.resource_key import ResourceKeyConfigError, check_resource_key_config_at_startup
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.fix_worker")


def build_executor(session, settings: Settings, *, google=None, redis=None, gate=None) -> FixExecutor:
    """One service graph per DB session. Dependencies are injectable for tests (fake Google only)."""
    google = google or google_client
    account_repo = GmbAccountRepository(session)
    oauth = GmbOAuthService(settings=settings, oauth_state_repo=OAuthStateRepository(session),
                            gmb_account_repo=account_repo, google_client=google)
    return FixExecutor(
        session=session, settings=settings, google=google, oauth=oauth, fix_repo=GmbAuditFixRepository(session),
        location_repo=GmbLocationRepository(session), account_repo=account_repo,
        context_repo=BusinessContextRepository(session), owner_service_repo=GmbOwnerServiceRepository(session),
        audit_repo=GmbAuditRepository(session), redis_client=redis or redis_client, gate=gate or restriction_gate,
    )


async def run_once(*, settings: Settings | None = None, **deps) -> int:
    """One pass. Returns how much work was done — 0 means nothing to do (the loop then sleeps)."""
    settings = settings or get_settings()
    async with database.session_scope() as session:
        handled = await build_executor(session, settings, **deps).sweep()
    if not settings.gmb_fix_enabled:
        return handled
    async with database.session_scope() as session:
        handled += await build_executor(session, settings, **deps).enqueue_reaudits()
    async with database.session_scope() as session:
        # GMB-AUTOFIX P3.6 (decision A1): make approved services fixes due. A no-op unless GMB_SERVICES_FIX_ENABLED
        # is also on; it only sets `next_attempt_at` (no Google call) — the claim below does the work.
        handled += await build_executor(session, settings, **deps).schedule_services()
    async with database.session_scope() as session:
        claimed = await build_executor(session, settings, **deps).claim_due()
    for fix_id, token in claimed:
        try:
            async with database.session_scope() as session:
                outcome = await build_executor(session, settings, **deps).execute(fix_id, token)
            logger.info("gmb_fix.item_processed", extra={"fix_id": str(fix_id), "outcome": outcome})
        except Exception:  # noqa: BLE001 - one bad fix must not stop the pass; its lease expires and is swept
            logger.exception("gmb_fix.item_crashed", extra={"fix_id": str(fix_id)})
    async with database.session_scope() as session:
        due = await build_executor(session, settings, **deps).due_reconciliations()
    progressed = 0
    for fix_id in due:
        try:
            async with database.session_scope() as session:
                await build_executor(session, settings, **deps).reconcile(fix_id)
            progressed += 1
        except Exception:  # noqa: BLE001
            logger.exception("gmb_fix.reconcile_crashed", extra={"fix_id": str(fix_id)})
            progressed += await _defer_crashed(fix_id, settings, deps)
    # P3.7.1: only reconciliations that moved on count as work. A crashed one counts only once its next read was
    # pushed back (so the next pass selects other fixes); one that could not even be deferred never keeps the loop
    # from sleeping.
    return handled + len(claimed) + progressed


async def _defer_crashed(fix_id, settings: Settings, deps: dict) -> int:
    """P3.7.1: after an unexpected reconciliation failure (rolled back), back the fix off in a fresh transaction.
    1 if deferred, else 0. Never raises: a failure here is logged and the pass goes on."""
    try:
        async with database.session_scope() as session:
            delay = await build_executor(session, settings, **deps).defer_crashed_reconciliation(fix_id)
    except Exception:  # noqa: BLE001
        logger.exception("gmb_fix.reconcile_defer_failed", extra={"fix_id": str(fix_id)})
        return 0
    if delay is None:
        return 0
    logger.warning("gmb_fix.reconcile_deferred", extra={"fix_id": str(fix_id), "delay_seconds": int(delay.total_seconds())})
    return 1


def report_resource_key_config(settings: Settings) -> bool:
    """GMB-AUTOFIX M2.1: checked at worker startup and reported (CRITICAL, reason code only — never a secret), but
    the worker keeps running: stopping it would also stop the read-only reconciliation of writes that may already
    be on Google. The API refuses to start and new proposals are refused instead, and since M2.4 every claim pass
    fails closed on it (`FixExecutor._claim_keyring`: nothing is claimed, `gmb_fix.claims_refused` each pass).
    True when valid or not required (both flags off)."""
    try:
        check_resource_key_config_at_startup(settings)
    except ResourceKeyConfigError as exc:
        logger.critical("gmb_fix_worker.resource_key_config_invalid", extra={"reason": exc.code})
        return False
    return True


async def run_forever() -> None:
    settings = get_settings()
    configure_gmb_logging(f"{settings.service_name}.fix-worker", settings.log_level)
    report_resource_key_config(settings)
    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=database.check_connection))
    logger.info("gmb_fix_worker.started", extra={
        "enabled": settings.gmb_fix_enabled, "poll_interval_seconds": settings.gmb_fix_poll_interval_seconds,
        "max_attempts": settings.gmb_fix_max_attempts, "ai_provider": settings.gmb_fix_ai_provider,
    })
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _handle_sigterm() -> None:
        logger.info("gmb_fix_worker.sigterm_received")
        shutdown.set()

    loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)
    try:
        while not shutdown.is_set():
            try:
                processed = await run_once(settings=settings)
            except Exception:  # noqa: BLE001 - one bad pass must not kill the worker
                logger.exception("gmb_fix_worker.pass_failed")
                processed = 0
            if processed == 0:
                with contextlib.suppress(TimeoutError, asyncio.TimeoutError):  # noqa: UP041
                    await asyncio.wait_for(shutdown.wait(), timeout=settings.gmb_fix_poll_interval_seconds)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await google_client.close()
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(run_forever())
