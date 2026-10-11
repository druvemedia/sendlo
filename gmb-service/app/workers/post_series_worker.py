"""GMB-10G: the recurring-series worker — a periodic, DB-scan-driven process
(`gmb-post-series-worker` in docker-compose). Same design as the other GMB workers:
NO RabbitMQ, bounded batches, one DB session per item, a global generation
concurrency cap, a SIGTERM trap, its own process so a slow AI call can never delay
the time-critical 10F publishing worker.

It contains NO scheduling or publishing logic of its own and NEVER publishes: every
decision lives in `GmbPostSeriesService`, and publication stays with the existing
10F `post_schedule_worker` -> 10E `publish()`. Each pass (`run_once`), in order:

  1. mirror terminal / scheduling 10F schedule outcomes onto occurrences and update
     the series breaker counters;
  2. convert APPROVED occurrence drafts that have no schedule into 10F schedules
     (idempotent backstop for the approval hook);
  3. expire occurrences that reached their time without approval;
  4. materialize future slots (rolling horizon, deterministic, `ON CONFLICT DO NOTHING`);
  5. recover stale GENERATING claims, then claim generation work (DB CAS) and generate
     drafts with bounded concurrency through the existing generation service;
  6. complete series whose end condition is satisfied;
  7. GMB-12C: run the post-image job queue (`run_image_jobs_once`): finalize
     exhausted image jobs, then claim (DB CAS) and run queued interactive images
     and stale-PENDING recoveries. Series drafts still generate their image
     inline in step 5; only a run that died is recovered here.

AI generation only ever runs AFTER the deterministic materialization + claim.
Correctness is DB compare-and-swap, not Redis, so several replicas may run.
"""

import asyncio
import contextlib
import signal
import uuid
from datetime import timedelta

from app.core.config import Settings, get_settings
from app.core.redis import redis_client
from app.db.session import database
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_post_generation_attempt_repository import GmbPostGenerationAttemptRepository
from app.repositories.gmb_post_schedule_repository import GmbPostScheduleRepository
from app.repositories.gmb_post_series_repository import GmbPostSeriesRepository
from app.services.ai.post_factory import get_post_generator
from app.services.gmb_post_generation_service import GmbPostGenerationService
from app.services.gmb_post_image_service import GmbPostImageService, run_image_jobs_once
from app.services.gmb_post_schedule_service import GmbPostScheduleService
from app.services.gmb_post_series_service import GmbPostSeriesService
from app.services.image.image_storage import MinioPostImageStore
from sendlo_shared.health import run_heartbeat
from app.core.log_privacy import configure_gmb_logging
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.post_series_worker")

_image_store: MinioPostImageStore | None = None


def _get_image_store(settings: Settings) -> MinioPostImageStore:
    global _image_store
    if _image_store is None:
        _image_store = MinioPostImageStore(settings)
    return _image_store


async def build_series_service(
    session, settings: Settings, *, generator=None, store=None, redis=None, image_service_factory=None,
    image_generator=None,
) -> GmbPostSeriesService:
    """One service graph per DB session. `generator` / `store` / `redis` /
    `image_service_factory` are injectable for tests; the defaults are exactly what
    the API's generation path uses (centrally configured text provider chain,
    10D image service when image mode is on)."""
    redis = redis or redis_client
    store = store or _get_image_store(settings)
    location_repo = GmbLocationRepository(session)
    context_repo = BusinessContextRepository(session)
    attempt_repo = GmbPostGenerationAttemptRepository(session)
    schedule_repo = GmbPostScheduleRepository(session)
    if image_service_factory is not None:
        image_service = image_service_factory(session)
    elif settings.gmb_post_image_mode != "off":
        image_service = GmbPostImageService(
            db=session, settings=settings, store=store, redis_client=redis, generator=image_generator
        )
    else:
        image_service = None
    generation = GmbPostGenerationService(
        db=session, settings=settings, location_repo=location_repo, context_repo=context_repo,
        attempt_repo=attempt_repo, generator=generator or await get_post_generator(settings), image_service=image_service,
    )
    account_repo = GmbAccountRepository(session)
    schedule_service = GmbPostScheduleService(
        db=session, settings=settings, redis_client=redis, schedule_repo=schedule_repo, attempt_repo=attempt_repo,
        location_repo=location_repo, account_repo=account_repo, context_repo=context_repo, image_store=store,
    )
    return GmbPostSeriesService(
        db=session, settings=settings, series_repo=GmbPostSeriesRepository(session), attempt_repo=attempt_repo,
        location_repo=location_repo, account_repo=account_repo, context_repo=context_repo, schedule_repo=schedule_repo,
        schedule_service=schedule_service, generation_service=generation, image_store=store,
    )


async def _with_service(settings: Settings, deps: dict, fn):
    async with database.session_scope() as session:
        service = await build_series_service(session, settings, **deps)
        return await fn(service)


async def run_once(*, settings: Settings | None = None, **deps) -> int:
    """One bounded pass; returns how many units of work were done (0 = idle, so the
    loop sleeps). Split from `run_forever` so tests drive one deterministic pass."""
    settings = settings or get_settings()
    batch = settings.gmb_post_series_batch_size
    work = 0

    # 1-3: mirror (+ breaker), approval backstop, expiry.
    work += await _with_service(settings, deps, lambda s: s.mirror_schedules(limit=batch))
    work += await _with_service(settings, deps, lambda s: s.schedule_approved(limit=batch))
    work += await _with_service(settings, deps, lambda s: s.expire())

    # 4: materialize (cheap, deterministic; before any AI work).
    async with database.session_scope() as session:
        due_series = await GmbPostSeriesRepository(session).list_active_for_materialize(limit=batch)
    for series_id in due_series:
        try:
            work += await _with_service(settings, deps, lambda s, sid=series_id: s.materialize_series(sid))
        except Exception:  # noqa: BLE001 - one series must not stop the pass
            logger.exception("gmb_post_series.materialize_failed", extra={"series_id": str(series_id)})

    # 5: stale generation recovery, then claim + generate with bounded concurrency.
    async with database.session_scope() as session:
        repo = GmbPostSeriesRepository(session)
        stale = await repo.list_stale_generating(ttl=timedelta(seconds=settings.gmb_post_series_claim_ttl_seconds), limit=batch)
        candidates = await repo.list_generation_candidates(
            batch=batch, per_location=settings.gmb_post_series_per_location_generation_cap,
            min_lead=timedelta(seconds=settings.gmb_post_series_min_generation_lead_seconds),
        )
    for occ_id, token in stale:
        try:
            await _with_service(settings, deps, lambda s, o=occ_id, t=token: s.recover_generation(o, t))
            work += 1
        except Exception:  # noqa: BLE001
            logger.exception("gmb_post_series.recovery_failed", extra={"occurrence_id": str(occ_id)})

    semaphore = asyncio.Semaphore(settings.gmb_post_series_generation_concurrency)

    async def _generate(occ_id: uuid.UUID) -> str:
        async with semaphore:
            return await _with_service(settings, deps, lambda s: s.run_generation(occ_id))

    results = await asyncio.gather(*(_generate(o) for o, _sid in candidates), return_exceptions=True)
    for (occ_id, _sid), result in zip(candidates, results):
        if isinstance(result, BaseException):
            logger.exception("gmb_post_series.item_crashed", extra={"occurrence_id": str(occ_id)}, exc_info=result)
        else:
            logger.info("gmb_post_series.item_processed", extra={"occurrence_id": str(occ_id), "outcome": result})
            if result not in ("claim_lost", "backpressure"):
                work += 1

    # 7 (run before completion so a long completion scan never delays images):
    # GMB-12C image jobs. Isolated: an image problem never fails the pass.
    try:
        work += await _run_image_jobs(settings, deps)
    except Exception:  # noqa: BLE001
        logger.exception("gmb_post_image.jobs_pass_failed")

    # 6: completion.
    async with database.session_scope() as session:
        finishing = await GmbPostSeriesRepository(session).list_active_with_end_condition(limit=batch)
    for series_id in finishing:
        try:
            if await _with_service(settings, deps, lambda s, sid=series_id: s.complete_series(sid)):
                work += 1
        except Exception:  # noqa: BLE001
            logger.exception("gmb_post_series.complete_failed", extra={"series_id": str(series_id)})
    return work


async def _run_image_jobs(settings: Settings, deps: dict) -> int:
    store = deps.get("store") or _get_image_store(settings)
    redis = deps.get("redis") or redis_client
    generator = deps.get("image_generator")

    def factory(session) -> GmbPostImageService:
        return GmbPostImageService(db=session, settings=settings, store=store, redis_client=redis, generator=generator)

    return await run_image_jobs_once(settings=settings, session_scope=database.session_scope, service_factory=factory)


async def run_forever() -> None:
    settings = get_settings()
    configure_gmb_logging(f"{settings.service_name}.post-series-worker", settings.log_level)

    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=database.check_connection))
    logger.info(
        "post_series_worker.started",
        extra={
            "poll_interval_seconds": settings.gmb_post_series_poll_interval_seconds,
            "batch_size": settings.gmb_post_series_batch_size,
            "generation_concurrency": settings.gmb_post_series_generation_concurrency,
            "horizon_days": settings.gmb_post_series_horizon_days,
            "min_generation_lead_seconds": settings.gmb_post_series_min_generation_lead_seconds,
        },
    )

    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _handle_sigterm() -> None:
        logger.info("post_series_worker.sigterm_received")
        shutdown.set()

    loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)

    try:
        while not shutdown.is_set():
            try:
                processed = await run_once(settings=settings)
            except Exception:  # noqa: BLE001 - a failed pass must not kill the worker
                logger.exception("gmb_post_series.pass_failed")
                processed = 0
            if processed == 0:
                with contextlib.suppress(TimeoutError, asyncio.TimeoutError):  # noqa: UP041
                    await asyncio.wait_for(shutdown.wait(), timeout=settings.gmb_post_series_poll_interval_seconds)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await redis_client.close()
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(run_forever())
