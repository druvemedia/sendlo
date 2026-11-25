"""GMB-10F: the one-time post-schedule worker — a periodic, DB-scan-driven
process (`gmb-post-schedule-worker` in docker-compose). Same design principles
as `reply_automation_worker.py`: NO RabbitMQ, a bounded scan, a global
concurrency semaphore, one DB session per item, a SIGTERM trap, its own process
so a slow Google call can never affect the API or any other worker.

This file contains NO scheduling or publishing logic of its own — every
decision lives in `GmbPostScheduleService` (atomic claim, fire-time
preconditions, delegation to the existing `GmbPostPublishingService.publish()`,
outcome mapping, stale-claim recovery). Per pass (`run_once`):

  1. MISSED sweep   — SCHEDULED rows more than the grace window overdue become
                      MISSED (never published late);
  2. stale recovery — PUBLISHING rows older than the claim TTL (a dead worker)
                      are taken over and resolved from the post's own 10E state;
  3. due scan       — SCHEDULED rows with `scheduled_for <= DB now()`, oldest
                      first, bounded by the batch size AND a per-location cap
                      (fairness), executed with bounded concurrency.

Every time comparison uses the DATABASE clock, never this host's. The claim is
a conditional UPDATE, so any number of worker instances may run: exactly one
claims a given schedule; the rest observe `claim_lost` and do nothing.
"""

import asyncio
import contextlib
import signal
import uuid
from datetime import timedelta

from app.core.config import Settings, get_settings
from app.core.google_client import google_client
from app.core.redis import redis_client
from app.db.session import database
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_post_generation_attempt_repository import GmbPostGenerationAttemptRepository
from app.repositories.gmb_post_schedule_repository import GmbPostScheduleRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.gmb_post_publishing_service import GmbPostPublishingService
from app.services.gmb_post_schedule_service import GmbPostScheduleService
from app.services.image.image_storage import MinioPostImageStore
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.health import run_heartbeat
from app.core.log_privacy import configure_gmb_logging
from app.core.account_restriction import restricted_location_ids, restriction_gate
from app.core.account_restriction import owner_allows
from app.models.gmb_post_schedule import GmbPostSchedule
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.post_schedule_worker")

#: H1 / M-2: an item's outcome when the per-item owner check refused it (row left exactly as it was).
DEFERRED_RESTRICTED = "deferred_restricted"

_image_store: MinioPostImageStore | None = None


def _get_image_store(settings: Settings) -> MinioPostImageStore:
    global _image_store
    if _image_store is None:
        _image_store = MinioPostImageStore(settings)
    return _image_store


def build_schedule_service(session, settings: Settings, *, store=None, google=None, redis=None) -> GmbPostScheduleService:
    """One service graph per DB session (an `AsyncSession` is not safe to share
    across concurrent coroutines). `store`/`google`/`redis` are injectable for
    tests; the defaults are the process-wide singletons every worker uses."""
    google = google or google_client
    redis = redis or redis_client
    store = store or _get_image_store(settings)
    account_repo = GmbAccountRepository(session)
    location_repo = GmbLocationRepository(session)
    attempt_repo = GmbPostGenerationAttemptRepository(session)
    schedule_repo = GmbPostScheduleRepository(session)
    context_repo = BusinessContextRepository(session)
    oauth_service = GmbOAuthService(
        settings=settings,
        oauth_state_repo=OAuthStateRepository(session),
        gmb_account_repo=account_repo,
        google_client=google,
    )
    publishing = GmbPostPublishingService(
        db=session,
        settings=settings,
        redis_client=redis,
        location_repo=location_repo,
        context_repo=context_repo,
        account_repo=account_repo,
        attempt_repo=attempt_repo,
        oauth_service=oauth_service,
        google_client=google,
        image_store=store,
        schedule_repo=schedule_repo,
    )
    return GmbPostScheduleService(
        db=session,
        settings=settings,
        redis_client=redis,
        schedule_repo=schedule_repo,
        attempt_repo=attempt_repo,
        location_repo=location_repo,
        account_repo=account_repo,
        context_repo=context_repo,
        image_store=store,
        publishing_service=publishing,
    )


async def _run_one(schedule_id: uuid.UUID, *, settings: Settings, **deps) -> str:
    # H1 / M-2: the due list excluded restricted owners, but the state can change before this item is reached —
    # re-checked fresh immediately before the claim + Google publish (the row stays SCHEDULED).
    if not await owner_allows(GmbPostSchedule, schedule_id, log_prefix="gmb_post_schedule"):
        return DEFERRED_RESTRICTED
    async with database.session_scope() as session:
        return await build_schedule_service(session, settings, **deps).run_due(schedule_id)


async def _recover_one(schedule_id: uuid.UUID, old_token, *, settings: Settings, **deps) -> str:
    # H1 / M-2: recovery may reconcile with Google (a GET) on the owner's behalf — not for a restricted or unknown
    # owner (the stale row is left as it is and reconsidered next pass).
    if not await owner_allows(GmbPostSchedule, schedule_id, log_prefix="gmb_post_schedule_recovery"):
        return DEFERRED_RESTRICTED
    async with database.session_scope() as session:
        return await build_schedule_service(session, settings, **deps).recover_stale(schedule_id, old_token)


async def run_once(*, settings: Settings | None = None, **deps) -> int:
    """One pass. Returns how many schedules were attempted (claimed-or-lost)
    plus recovered — 0 means nothing to do (the loop then sleeps). Items the
    per-item owner check deferred are not counted (H1 / M2-A). Split from
    `run_forever` so tests drive exactly one deterministic pass."""
    settings = settings or get_settings()

    async with database.session_scope() as session:
        service = build_schedule_service(session, settings, **deps)
        await service.mark_overdue()
        repo = GmbPostScheduleRepository(session)
        # Sendlo V1.1 §5.7: never publish for an owner with an open
        # account-deletion request; when restriction state is UNKNOWN, publish
        # nothing this pass (fail closed — the rows stay SCHEDULED/due).
        # H1 / M2-A: the same applies to stale-claim recovery (it may reconcile
        # with Google on the owner's behalf): restricted owners' stale rows are
        # excluded in the query, so they never take the oldest-first recovery
        # slots from active owners, and while the state is UNKNOWN nothing is
        # selected — the rows stay PUBLISHING, untouched, for a later pass.
        restricted = await restriction_gate.restricted_set()
        if restricted is None:
            logger.warning("gmb_post_schedule.deferred_restriction_unknown")
            stale, due = [], []
        else:
            excluded = await restricted_location_ids(session, restricted)
            stale = await repo.list_stale_publishing(
                ttl=timedelta(seconds=settings.gmb_post_schedule_claim_ttl_seconds),
                limit=settings.gmb_post_schedule_batch_size,
                exclude_location_ids=excluded,
            )
            due = await repo.list_due(
                batch_size=settings.gmb_post_schedule_batch_size,
                per_location_max=settings.gmb_post_schedule_per_location_max_per_cycle,
                exclude_location_ids=excluded,
            )

    if not stale and not due:
        return 0

    semaphore = asyncio.Semaphore(settings.gmb_post_schedule_concurrency)

    async def _bounded(coro_factory):
        async with semaphore:
            return await coro_factory()

    jobs = [(sid, lambda sid=sid, tok=tok: _recover_one(sid, tok, settings=settings, **deps)) for sid, tok in stale]
    jobs += [(sid, lambda sid=sid: _run_one(sid, settings=settings, **deps)) for sid, _loc in due]
    results = await asyncio.gather(*(_bounded(f) for _sid, f in jobs), return_exceptions=True)
    worked = 0
    for (sid, _f), result in zip(jobs, results):
        if isinstance(result, BaseException):
            # `run_due` / `recover_stale` contain their own errors; this is a
            # second safety net so one item's crash cannot cancel the others.
            logger.exception("gmb_post_schedule.item_crashed", extra={"schedule_id": str(sid)}, exc_info=result)
            worked += 1
        elif result == DEFERRED_RESTRICTED:
            # H1 / M2-A: refused by the per-item owner check — not work done, so a pass of
            # only deferred items returns 0 and the loop sleeps instead of spinning.
            logger.info("gmb_post_schedule.item_deferred", extra={"schedule_id": str(sid)})
        else:
            logger.info("gmb_post_schedule.item_processed", extra={"schedule_id": str(sid), "outcome": result})
            worked += 1
    return worked


async def run_forever() -> None:
    settings = get_settings()
    configure_gmb_logging(f"{settings.service_name}.post-schedule-worker", settings.log_level)

    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=database.check_connection))
    logger.info(
        "post_schedule_worker.started",
        extra={
            "poll_interval_seconds": settings.gmb_post_schedule_poll_interval_seconds,
            "batch_size": settings.gmb_post_schedule_batch_size,
            "concurrency": settings.gmb_post_schedule_concurrency,
            "per_location_max_per_cycle": settings.gmb_post_schedule_per_location_max_per_cycle,
            "claim_ttl_seconds": settings.gmb_post_schedule_claim_ttl_seconds,
            "overdue_grace_seconds": settings.gmb_post_schedule_overdue_grace_seconds,
        },
    )

    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _handle_sigterm() -> None:
        logger.info("post_schedule_worker.sigterm_received")
        shutdown.set()

    loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)

    try:
        while not shutdown.is_set():
            try:
                processed = await run_once(settings=settings)
            except Exception:  # noqa: BLE001 - a failed pass must not kill the worker
                logger.exception("gmb_post_schedule.pass_failed")
                processed = 0
            if processed == 0:
                with contextlib.suppress(TimeoutError, asyncio.TimeoutError):  # noqa: UP041
                    await asyncio.wait_for(shutdown.wait(), timeout=settings.gmb_post_schedule_poll_interval_seconds)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await redis_client.close()
        await google_client.close()
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(run_forever())
