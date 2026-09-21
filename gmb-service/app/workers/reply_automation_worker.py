"""GMB-9F: the periodic, DB-backed scanner/worker for unattended Google
review-reply generation, validation, approval and publishing — see
`GmbReplyGenerationService.automate_review` for the actual per-review
logic (generate -> stricter validate -> auto-approve -> publish, all
inside one fail-closed lock hold, no grace period). This worker's own
job is narrow: find locations with `reply_mode == 'AUTO_4_5'` AND an
ACTIVE explicit consent (GMB-9D), find eligible 4/5-star reviews within
each (bounded per location per cycle), and hand each one to
`automate_review` — this file itself never calls the AI generator,
never calls Google, and never touches Redis locks directly.

Locked architectural decision (GMB-9F): a periodic DATABASE scan, NOT a
consumer of `gmb.review.discovered` — review-sync already publishes that
event (see `review_sync_worker.py`), but this worker deliberately does
not bind to it. A scan is safe to run repeatedly (idempotent — see
`GmbReviewRepository.list_eligible_for_automation`'s own query, which
naturally stops selecting a review the moment it is no longer eligible)
and correctly picks up the EXISTING backlog of already-retained,
already-synced reviews the moment consent is granted, which an
event-only trigger (fired only at discovery time) would never do for
reviews that were already in the database before automation existed.

Postgres + Redis + Google (via `GmbReplyGenerationService`'s own
dependencies) — deliberately NO RabbitMQ: this worker publishes nothing
and consumes nothing, so no exchange/queue declaration is needed here
(contrast `review_sync_worker.py`, which both consumes the incoming
schedule and pre-declares the queue a later phase will consume from).

Runs as its own process (`gmb-reply-automation-worker` in
docker-compose), separate from the API, `gmb-review-sync-worker`, and
every retention worker — a slow/misbehaving automation pass, or one that
temporarily can't reach Redis/Google, must never affect any of those.
"""

import asyncio
import contextlib
import signal
import uuid

from app.core.config import Settings, get_settings
from app.core.google_client import google_client
from app.core.redis import redis_client
from app.db.session import database
from app.repositories.automation_settings_repository import AutomationSettingsRepository
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_reply_generation_attempt_repository import (
    GmbReplyGenerationAttemptRepository,
)
from app.repositories.gmb_review_repository import GmbReviewRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.repositories.reply_automation_consent_repository import GmbReplyAutomationConsentRepository
from app.services.ai.factory import get_reply_generator
from app.services.gmb_reply_generation_service import GmbReplyGenerationService
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.reply_automation_worker")


async def _process_one_review(review_id: uuid.UUID, location_id: uuid.UUID, *, settings: Settings) -> dict:
    """Opens its own DB session — required for concurrent processing,
    same reasoning as `review_sync_worker._sync_one_location`: an
    `AsyncSession` is not safe to share across coroutines running at the
    same time. Builds a fresh `GmbReplyGenerationService` per review (same
    convention `app/api/deps.py::get_reply_generation_service` uses for
    one HTTP request) and delegates entirely to `automate_review` — this
    function has no automation logic of its own.
    """
    async with database.session_scope() as session:
        oauth_service = GmbOAuthService(
            settings=settings,
            oauth_state_repo=OAuthStateRepository(session),
            gmb_account_repo=GmbAccountRepository(session),
            google_client=google_client,
        )
        service = GmbReplyGenerationService(
            db=session,
            settings=settings,
            redis_client=redis_client,
            location_repo=GmbLocationRepository(session),
            review_repo=GmbReviewRepository(session),
            context_repo=BusinessContextRepository(session),
            automation_repo=AutomationSettingsRepository(session),
            attempt_repo=GmbReplyGenerationAttemptRepository(session),
            account_repo=GmbAccountRepository(session),
            oauth_service=oauth_service,
            google_client=google_client,
            generator=await get_reply_generator(settings),
            consent_repo=GmbReplyAutomationConsentRepository(session),
        )
        return await service.automate_review(review_id=review_id, location_id=location_id)


async def run_once(*, settings: Settings | None = None) -> int:
    """One scan pass: finds every consented, `AUTO_4_5` location due for
    consideration, collects its eligible reviews (bounded per location by
    `gmb_reply_automation_per_location_max_per_cycle`), then processes all
    of them with a global concurrency cap
    (`gmb_reply_automation_concurrency`). Returns how many reviews were
    attempted. Split out from `run_forever` so tests can drive exactly one
    pass deterministically — same reasoning as every other worker's
    `run_once` in this codebase.
    """
    settings = settings or get_settings()
    now = utcnow()

    async with database.session_scope() as session:
        locations = await GmbLocationRepository(session).list_enabled_for_reply_automation(
            now=now, limit=settings.gmb_reply_automation_batch_size
        )
        candidates: list[tuple[uuid.UUID, uuid.UUID]] = []
        for location in locations:
            reviews = await GmbReviewRepository(session).list_eligible_for_automation(
                location.id, now=now, limit=settings.gmb_reply_automation_per_location_max_per_cycle
            )
            candidates.extend((review.id, location.id) for review in reviews)

    if not candidates:
        return 0

    semaphore = asyncio.Semaphore(settings.gmb_reply_automation_concurrency)

    async def _bounded(review_id: uuid.UUID, location_id: uuid.UUID) -> dict:
        async with semaphore:
            return await _process_one_review(review_id, location_id, settings=settings)

    # `automate_review` itself never raises (see its own docstring) — this
    # `return_exceptions=True` gather is a second, redundant safety net for
    # a genuinely unexpected bug in this worker's own code (e.g. a DB
    # session error), so one candidate's crash can never cancel every
    # OTHER candidate already in flight in the same pass.
    results = await asyncio.gather(*(_bounded(r, loc) for r, loc in candidates), return_exceptions=True)
    for (review_id, location_id), result in zip(candidates, results):
        if isinstance(result, BaseException):
            logger.exception(
                "gmb_reply_automation.review_processing_crashed",
                extra={"gmb_review_id": str(review_id), "gmb_location_id": str(location_id)},
                exc_info=result,
            )
        else:
            logger.info(
                "gmb_reply_automation.review_processed",
                extra={"gmb_review_id": str(review_id), "gmb_location_id": str(location_id), **result},
            )
    return len(candidates)


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.reply-automation-worker", settings.log_level)

    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=database.check_connection))
    logger.info(
        "reply_automation_worker.started",
        extra={
            "poll_interval_seconds": settings.gmb_reply_automation_poll_interval_seconds,
            "batch_size": settings.gmb_reply_automation_batch_size,
            "concurrency": settings.gmb_reply_automation_concurrency,
            "per_location_max_per_cycle": settings.gmb_reply_automation_per_location_max_per_cycle,
        },
    )

    # Same local SIGTERM trap every other worker in this codebase uses —
    # `docker stop` breaks the poll wait immediately and runs the existing
    # `finally:` cleanup, instead of the OS killing the process mid-cycle.
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _handle_sigterm() -> None:
        logger.info("reply_automation_worker.sigterm_received")
        shutdown.set()

    loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)

    try:
        while not shutdown.is_set():
            try:
                processed = await run_once(settings=settings)
            except Exception:  # noqa: BLE001 - a failed pass must not kill the worker
                logger.exception("gmb_reply_automation.pass_failed")
                processed = 0
            if processed == 0:
                with contextlib.suppress(TimeoutError, asyncio.TimeoutError):  # noqa: UP041 - explicit for clarity
                    await asyncio.wait_for(
                        shutdown.wait(), timeout=settings.gmb_reply_automation_poll_interval_seconds
                    )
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
