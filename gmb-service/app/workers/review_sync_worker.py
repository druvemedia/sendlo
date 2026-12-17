"""Synchronizes Google Business Profile reviews for every enabled,
connected location on a configurable interval, with per-location jitter
(avoids a thundering herd, especially right after a restart), a
concurrency cap (respects Google's project-level quota), and bounded
retry/backoff on transient failures — see `review_sync_service.py` for the
actual sync/retry logic, which this worker only schedules and fans out.

One responsibility, per the approved architecture: reliably synchronize
reviews into Postgres and publish `gmb.review.discovered`. Never calls
OpenAI, never generates or publishes a reply, never touches usage.

Audit XS-03 adds a small side duty at the start of each pass: finishing Google
revocations a disconnect could not confirm (`finish_disconnects`).

GMB-CONNECTION-1 adds one read-only side duty, because this worker already
visits exactly the right locations on a short cadence: refreshing a
location's Google profile (`LocationService.refresh_profile`) before its
30-day Content expiry — see `profile_refresh_due` below. GMB-RETENTION-1
adds the same for discovery (`discovery_refresh_due`), once per account.

Runs as its own process (see `__main__` below / the
`gmb-review-sync-worker` service in docker-compose), separate from the API
process — a slow or misbehaving Google call here must never affect OAuth
connects or the business-context/automation-settings API.
"""

import asyncio
import contextlib
import signal
from datetime import datetime, timedelta

from app.core.config import Settings, get_settings
from app.core.google_client import google_client
from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.models.enums import GmbProfileSyncStatus
from app.models.gmb_location import GmbLocation
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_review_repository import GmbReviewRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.location_service import LocationService
from app.services.oauth_service import GmbOAuthService
from app.services.review_sync_service import ReviewSyncService
from sendlo_shared.constants import DEFAULT_EVENTS_EXCHANGE
from sendlo_shared.health import run_heartbeat
from app.core.log_privacy import configure_gmb_logging
from app.core.account_restriction import owner_allows, restricted_scope
from sendlo_shared.logging import get_logger
from sendlo_shared.rabbitmq import (
    dead_letter_queue_arguments,
    declare_dead_letter_queue,
    get_dead_letter_queue_depth,
)
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.review_sync_worker")


async def _sync_one_location(location_id, *, settings: Settings) -> None:
    """Opens its own DB session — required for concurrent processing: an
    `AsyncSession` is not safe to share across coroutines running at the
    same time (see `Settings.gmb_review_sync_concurrency`'s docstring).
    """
    async with database.session_scope() as session:
        location_repo = GmbLocationRepository(session)
        account_repo = GmbAccountRepository(session)
        review_repo = GmbReviewRepository(session)
        oauth_service = GmbOAuthService(
            settings=settings,
            oauth_state_repo=OAuthStateRepository(session),
            gmb_account_repo=account_repo,
            google_client=google_client,
            # The only GMB process that owns a broker connection: a grant it
            # retires publishes `gmb.status.changed` after the retirement
            # commits (previously published by `ReviewSyncService` itself).
            event_publisher=event_publisher,
        )
        sync_service = ReviewSyncService(
            settings=settings,
            oauth_service=oauth_service,
            google_client=google_client,
            account_repo=account_repo,
            location_repo=location_repo,
            review_repo=review_repo,
            event_publisher=event_publisher,
        )

        # GMB-3: `now=` applies the same opportunistic Content-expiry
        # clearing every other GMB-2 read path applies (see
        # `GmbLocationRepository._apply_content_expiry`) — without it, a
        # location whose `google_content_expires_at` passed since it was
        # last read could still carry a stale-but-not-yet-cleared
        # `google_location_resource` here, and this is the read that
        # decides whether reviews.list is actually called. Applying expiry
        # at the point of use is what makes the "never send an expired
        # identifier to Google" guarantee (see `review_sync_service.py`'s
        # module docstring) hold regardless of whether the periodic
        # profile-retention-worker sweep has run yet.
        location = await location_repo.get_by_id(location_id, now=utcnow())
        if location is None or not location.enabled:
            # Disabled/deleted between selection and processing — skip
            # quietly, it will simply not be selected again.
            return
        account = await account_repo.get_by_id(location.gmb_account_id)
        if account is None or not account.connected:
            return
        if location.google_location_resource is None:
            # Content expired (just cleared above, or already cleared by a
            # prior read/sweep). No safe deterministic signal survives
            # expiry to auto-rediscover and relink this row (see
            # `GmbLocation`'s module docstring) — guessing which freshly
            # discovered Google location "is really" this one would risk
            # attaching the wrong location, which is explicitly forbidden.
            # Skip quietly; the business owner must re-run discovery and
            # explicitly re-select/re-enable, same as `location_service.py`
            # `_sync_profile`'s identical guard for profile sync.
            logger.info(
                "review_sync_worker.skipped_expired_identifier",
                extra={"gmb_location_id": str(location.id)},
            )
            return

        location_service = LocationService(
            settings=settings,
            gmb_account_repo=account_repo,
            gmb_location_repo=location_repo,
            google_client=google_client,
            oauth_service=oauth_service,
        )
        if settings.gmb_profile_refresh_enabled and discovery_refresh_due(location, now=utcnow(), settings=settings):
            if await _claim_profile_refresh(location.gmb_account_id, settings=settings, prefix=_DISCOVERY_REFRESH_CLAIM_PREFIX):
                await _refresh_discovery(session, location_service, account=account, location=location)

        if settings.gmb_profile_refresh_enabled and profile_refresh_due(location, now=utcnow(), settings=settings):
            if await _claim_profile_refresh(location.id, settings=settings):
                await location_service.refresh_profile(location)
                # Committed on its own so an unexpected review-sync crash
                # below (which rolls this session back) cannot discard a
                # successful refresh the claim would then block for hours.
                await session.commit()
                _log_profile_refresh_outcome(location)

        await sync_service.sync_location(location=location, account=account)


# GMB-CONNECTION-1: automatic profile refresh. A location's Google profile
# was previously fetched only at enable-time, so an enabled location nobody
# reopened reached its 30-day Content expiry and lost its identifiers. This
# worker already visits every enabled, connected location with a live
# identifier every ~30 minutes, so it re-runs the unchanged `_sync_profile`
# here once the last successful fetch is older than the refresh interval.
_PROFILE_REFRESH_CLAIM_PREFIX = "gmb-profile-refresh"
_EXPIRY_WARNING_WINDOW = timedelta(days=3)


def profile_refresh_due(location: GmbLocation, *, now: datetime, settings: Settings) -> bool:
    if location.google_location_resource is None:
        return False
    expires_at = location.google_content_expires_at
    if expires_at is not None and expires_at - now <= timedelta(
        seconds=settings.gmb_profile_refresh_min_remaining_seconds
    ):
        # Too close to expiry: the retention sweep could clear the row while
        # this refresh is in flight. Let it expire rather than race it.
        return False
    last = location.last_profile_synced_at
    return last is None or now - last >= timedelta(days=settings.gmb_profile_refresh_interval_days)


async def _claim_profile_refresh(key_id, *, settings: Settings, prefix: str = _PROFILE_REFRESH_CLAIM_PREFIX) -> bool:
    """At most one refresh attempt per location (profile) or per account
    (discovery) per backoff window, across every worker process. Fails open:
    a Redis outage must not stop refreshes — the worst case is one extra
    Google read per pass."""
    try:
        return await redis_client.acquire_idempotency_lock(
            f"{prefix}:{key_id}",
            ttl_seconds=settings.gmb_profile_refresh_failure_backoff_seconds,
        )
    except Exception:  # noqa: BLE001 - fail open, see docstring
        logger.warning("gmb_profile_refresh.claim_unavailable", extra={"claim": prefix, "id": str(key_id)})
        return True


# GMB-RETENTION-1: the retention clock runs from the EARLIEST fetch of the
# Content a row holds, and `locations.get` cannot renew the discovery-only
# Content (the account resource, `is_verified`). So discovery — previously
# manual only — is re-run for the account here on the same weekly cadence;
# without it an active location would expire 30 days after its owner last
# opened the locations list. Unchanged `discover_locations`: same Google
# calls, same upsert (a location newly added on Google appears disabled).
_DISCOVERY_REFRESH_CLAIM_PREFIX = "gmb-discovery-refresh"


def discovery_refresh_due(location: GmbLocation, *, now: datetime, settings: Settings) -> bool:
    if location.google_location_resource is None:
        return False
    expires_at = location.google_content_expires_at
    if expires_at is not None and expires_at - now <= timedelta(
        seconds=settings.gmb_profile_refresh_min_remaining_seconds
    ):
        return False
    last = location.last_synced_at
    return last is None or now - last >= timedelta(days=settings.gmb_profile_refresh_interval_days)


async def _refresh_discovery(session, location_service: LocationService, *, account, location: GmbLocation) -> None:
    """Never raises: a failed re-discovery (auth, rate limit, Google error) is
    logged and rolled back to its savepoint; review sync continues and the
    claim throttles the next attempt."""
    try:
        async with session.begin_nested():
            await location_service.discover_locations(user_id=account.user_id, account_id=account.id)
        await session.commit()
        logger.info("gmb_discovery_refresh.succeeded", extra={"gmb_account_id": str(account.id)})
    except Exception as exc:  # noqa: BLE001 - see docstring
        logger.warning("gmb_discovery_refresh.failed", extra={"gmb_account_id": str(account.id),
                                                               "error_type": type(exc).__name__})
        # The savepoint rollback expires whatever it touched; reload before
        # review sync reads these rows again (no implicit IO in async).
        await session.refresh(account)
        await session.refresh(location)


def _log_profile_refresh_outcome(location: GmbLocation) -> None:
    extra = {"gmb_location_id": str(location.id), "profile_sync_status": location.profile_sync_status.value}
    if location.profile_sync_status == GmbProfileSyncStatus.OK:
        logger.info("gmb_profile_refresh.succeeded", extra=extra)
        return
    expires_at = location.google_content_expires_at
    if expires_at is not None and expires_at - utcnow() <= _EXPIRY_WARNING_WINDOW:
        logger.warning("gmb_profile_refresh.failing_near_expiry", extra={**extra, "expires_at": expires_at.isoformat()})
    else:
        logger.warning("gmb_profile_refresh.failed", extra=extra)


_REVOCATION_BATCH = 20


async def finish_disconnects(*, settings: Settings) -> int:
    """Audit XS-03: retries Google revocations that a disconnect could not confirm. One session per account, one
    after the other (there are few). Not subject to the account-restriction gate: it only ends access. Lives here
    because this worker already calls Google with a short interval. Returns how many were finished."""
    async with database.session_scope() as session:
        due = await GmbAccountRepository(session).list_revocations_due(limit=_REVOCATION_BATCH)
    finished = 0
    for account_id, generation in due:
        try:
            async with database.session_scope() as session:
                service = GmbOAuthService(
                    settings=settings, oauth_state_repo=OAuthStateRepository(session),
                    gmb_account_repo=GmbAccountRepository(session), google_client=google_client,
                )
                # Task 9B: only for the credentials it was listed for; a reconnect since then makes it a no-op.
                finished += await service.revoke_disconnected(account_id, generation=generation) == "done"
        except Exception:  # noqa: BLE001 - still due; tried again next pass
            logger.exception("gmb_account.revocation_retry_failed", extra={"gmb_account_id": str(account_id)})
    return finished


async def run_once(*, settings: Settings | None = None) -> int:
    """Process one batch of due locations, plus one content-retention
    deletion sweep. Returns how many locations were attempted. Split out
    from `run_forever` so tests can drive exactly one pass deterministically
    — same reasoning as every other worker's `run_once`.
    """
    settings = settings or get_settings()
    now = utcnow()
    try:
        await finish_disconnects(settings=settings)
    except Exception:  # noqa: BLE001 - must never stop review sync
        logger.exception("gmb_account.revocation_retries_failed")

    async with database.session_scope() as session:
        # H1 / M-2: restricted owners' locations are not synced (Google reads, new review rows, profile refresh) and
        # never take batch slots; unknown state -> no sync this pass. The content-retention deletion below is cleanup
        # and always runs.
        scope = await restricted_scope(session)
        if scope is None:
            logger.warning("gmb_review_sync.deferred_restriction_unknown")
            due_locations = []
        else:
            due_locations = await GmbLocationRepository(session).get_due_for_review_sync(
                now=now, limit=settings.gmb_review_sync_batch_size, exclude_location_ids=scope
            )
        deleted = await GmbReviewRepository(session).delete_expired_reviews(now=now)
        if deleted:
            logger.info("gmb_review_sync.expired_reviews_deleted", extra={"count": deleted})

    if not due_locations:
        return 0

    semaphore = asyncio.Semaphore(settings.gmb_review_sync_concurrency)

    async def _bounded(location_id) -> None:
        async with semaphore:
            # H1 / M-2: fresh owner check immediately before this location's Google calls.
            if not await owner_allows(GmbLocation, location_id, log_prefix="gmb_review_sync"):
                return
            await _sync_one_location(location_id, settings=settings)

    # GMB-3: `return_exceptions=True` — `sync_location` itself never raises
    # (every classified Google failure is captured into the location's own
    # status), but a genuinely unexpected bug (e.g. malformed Google data
    # `ReviewSyncService` didn't anticipate) must still not cancel every
    # OTHER location's in-flight sync in this same batch. One bad location
    # is logged and skipped; the batch converges on the rest.
    results = await asyncio.gather(*(_bounded(location.id) for location in due_locations), return_exceptions=True)
    for location, result in zip(due_locations, results):
        if isinstance(result, BaseException):
            logger.exception(
                "gmb_review_sync.location_processing_crashed",
                extra={"gmb_location_id": str(location.id)},
                exc_info=result,
            )
    return len(due_locations)


async def _declare_review_discovered_queue(settings: Settings) -> None:
    """Pre-provisions the durable queue Phase 5's AI worker will consume
    `gmb.review.discovered` from, bound now even though nothing consumes
    it yet — so no event published between Phase 2 and Phase 5 is lost.
    Declared (not `consume()`d) once at startup; safe to run every
    startup, `declare_queue`/`declare_exchange` are idempotent.
    """
    exchange = await rabbitmq_client.declare_exchange(DEFAULT_EVENTS_EXCHANGE)
    dlq_routing_key = f"{settings.gmb_review_discovered_queue}.dlq"
    queue = await rabbitmq_client.declare_queue(
        settings.gmb_review_discovered_queue,
        arguments=dead_letter_queue_arguments(dead_letter_routing_key=dlq_routing_key),
    )
    await queue.bind(exchange, routing_key="gmb.review.discovered")
    await declare_dead_letter_queue(
        rabbitmq_client, queue_name=settings.gmb_review_discovered_queue, routing_key=dlq_routing_key
    )


async def _log_review_discovered_dlq_depth(settings: Settings) -> None:
    depth = await get_dead_letter_queue_depth(rabbitmq_client, queue_name=settings.gmb_review_discovered_queue)
    queue = f"{settings.gmb_review_discovered_queue}.dlq"
    if depth:
        logger.warning("dlq.depth", extra={"queue": queue, "message_count": depth})
    else:
        logger.info("dlq.depth", extra={"queue": queue, "message_count": depth})


async def run_forever() -> None:
    settings = get_settings()
    configure_gmb_logging(f"{settings.service_name}.review-sync-worker", settings.log_level)

    await rabbitmq_client.connect()
    await _declare_review_discovered_queue(settings)
    heartbeat_task = asyncio.create_task(
        run_heartbeat(
            is_healthy=rabbitmq_client.check_connection,
            dlq_check=lambda: _log_review_discovered_dlq_depth(settings),
        )
    )
    logger.info(
        "review_sync_worker.started",
        extra={
            "poll_interval_seconds": settings.gmb_review_sync_poll_interval_seconds,
            "sync_interval_seconds": settings.gmb_review_sync_interval_seconds,
            "jitter_seconds": settings.gmb_review_sync_jitter_seconds,
            "concurrency": settings.gmb_review_sync_concurrency,
        },
    )

    # GMB-3: same local SIGTERM trap `app/workers/profile_retention_worker.py`
    # / review-service's `retention_worker.py` already use — `docker stop`
    # then breaks the poll wait immediately and runs the existing `finally:`
    # cleanup, instead of the OS killing the process mid-cycle. No change
    # to `run_once`'s batching, scheduling, or per-location isolation.
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _handle_sigterm() -> None:
        logger.info("review_sync_worker.sigterm_received")
        shutdown.set()

    loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)

    try:
        while not shutdown.is_set():
            processed = await run_once(settings=settings)
            if processed == 0:
                with contextlib.suppress(TimeoutError, asyncio.TimeoutError):  # noqa: UP041 - explicit for clarity
                    await asyncio.wait_for(
                        shutdown.wait(), timeout=settings.gmb_review_sync_poll_interval_seconds
                    )
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await rabbitmq_client.close()
        await redis_client.close()
        await google_client.close()
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(run_forever())
