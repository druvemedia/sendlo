"""GMB-PHOTOS-1: the business-photo worker (`gmb-location-photo-worker` in docker-compose).

A periodic DB-scan worker, same design as `gmb_audit_worker.py`: NO RabbitMQ, a bounded
scan, a concurrency semaphore, one DB session per photo, a SIGTERM trap, its own process
so slow Google uploads never affect the API or any other worker. Every claim is a
conditional UPDATE, so more than one replica is safe. Deliberately NOT part of the
post-series worker's generated-image job loop: different data, different Google API.

Per pass (`run_once`):
  1. retention — ALWAYS (even with the feature off): clear Google media names past their
                 Content window; delete private copies past their local retention;
  2. stale     — runs abandoned by a dead worker (claim older than the TTL): re-queued if
                 the create was never sent, else UNKNOWN (never re-sent automatically);
  3. queued    — only when GMB_LOCATION_PHOTOS_ENABLED: due QUEUED photos, oldest first,
                 uploaded with bounded concurrency (`LocationPhotoPublisher`).
"""

import asyncio
import contextlib
import signal
import uuid
from datetime import timedelta

from app.core.config import Settings, get_settings
from app.core.google_client import google_client
from app.core.log_privacy import configure_gmb_logging
from app.db.session import database
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_photo_repository import GmbLocationPhotoRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.image.photo_storage import LocationPhotoStore
from app.services.location_photo_service import LocationPhotoPublisher
from app.services.oauth_service import GmbOAuthService
from app.core.account_restriction import owner_allows, restricted_scope
from app.models.gmb_location_photo import GmbLocationPhoto
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.location_photo_worker")


def build_publisher(session, settings: Settings, *, google=None, store: LocationPhotoStore | None = None):
    """One service graph per DB session; `google`/`store` are injectable for tests."""
    google = google or google_client
    account_repo = GmbAccountRepository(session)
    return LocationPhotoPublisher(
        db=session,
        settings=settings,
        photo_repo=GmbLocationPhotoRepository(session),
        location_repo=GmbLocationRepository(session),
        account_repo=account_repo,
        store=store or LocationPhotoStore(settings),
        oauth_service=GmbOAuthService(
            settings=settings,
            oauth_state_repo=OAuthStateRepository(session),
            gmb_account_repo=account_repo,
            google_client=google,
        ),
        google_client=google,
    )


async def run_retention(*, settings: Settings, store: LocationPhotoStore | None = None) -> tuple[int, int]:
    now = utcnow()
    cleared = 0
    while True:
        async with database.session_scope() as session:
            n = await GmbLocationPhotoRepository(session).clear_expired_google_content(
                now=now, limit=settings.gmb_location_photo_batch_size * 10
            )
        cleared += n
        if n < settings.gmb_location_photo_batch_size * 10:
            break
    cutoff = now - timedelta(days=settings.gmb_location_photo_local_retention_days)
    deleted = unconfirmed = 0
    while True:
        batch_failed = 0
        async with database.session_scope() as session:
            rows = await GmbLocationPhotoRepository(session).list_local_copies_expired(
                cutoff=cutoff, limit=settings.gmb_location_photo_batch_size * 10
            )
            if not rows:
                break
            store = store or LocationPhotoStore(settings)
            for row in rows:
                # The reference is cleared ONLY on a confirmed delete; otherwise the row is
                # re-selected next tick (deleting an already-absent object is a confirmed no-op).
                if await store.delete(key=row.object_key):
                    row.object_key = None
                    deleted += 1
                else:
                    batch_failed += 1
                    logger.warning("gmb_photo.local_copy_delete_unconfirmed", extra={
                        "photo_id": str(row.id), "location_id": str(row.gmb_location_id), "operation": "retention",
                    })
        unconfirmed += batch_failed
        # Unconfirmed rows stay selectable: stop for this tick instead of re-reading them in a loop.
        if batch_failed or len(rows) < settings.gmb_location_photo_batch_size * 10:
            break
    if cleared or deleted or unconfirmed:
        logger.info("gmb_photo.retention", extra={
            "google_names_cleared": cleared, "local_copies_deleted": deleted, "local_copies_unconfirmed": unconfirmed,
        })
    return cleared, deleted


async def _run_one(photo_id: uuid.UUID, *, settings: Settings, **deps) -> str:
    # H1 / M-2: the owner's restriction state, read fresh immediately before the claim + Google upload. Restricted or
    # unknown -> no claim (the photo stays QUEUED, no attempt consumed), no Google call.
    if not await owner_allows(GmbLocationPhoto, photo_id, log_prefix="gmb_photo"):
        return "deferred_restricted"
    async with database.session_scope() as session:
        token = await GmbLocationPhotoRepository(session).claim(photo_id)
        await session.commit()
        if token is None:
            return "not_claimed"  # another replica got it, or it was retried/deleted meanwhile
        return await build_publisher(session, settings, **deps).run(photo_id, token)


async def run_once(*, settings: Settings | None = None, **deps) -> int:
    """One pass. Returns how many photos were attempted plus stale runs handled —
    0 means nothing to do (the loop then sleeps)."""
    settings = settings or get_settings()
    try:
        await run_retention(settings=settings, store=deps.get("store"))
    except Exception:  # noqa: BLE001 - retried next pass; never blocks uploads
        logger.exception("gmb_photo.retention_failed")

    handled = 0
    async with database.session_scope() as session:
        repo = GmbLocationPhotoRepository(session)
        stale = await repo.list_stale(
            ttl=timedelta(seconds=settings.gmb_location_photo_claim_ttl_seconds),
            limit=settings.gmb_location_photo_batch_size,
        )
        for photo_id, token in stale:
            outcome = await repo.takeover_stale(
                photo_id, old_token=token, max_attempts=settings.gmb_location_photo_max_attempts
            )
            logger.info("gmb_photo.stale_run", extra={"photo_id": str(photo_id), "outcome": outcome})
            handled += 1

    if not settings.gmb_location_photos_enabled:
        return handled
    async with database.session_scope() as session:
        # H1 / M-2: restricted owners' photos never take batch slots; unknown state -> no uploads this pass.
        scope = await restricted_scope(session)
        if scope is None:
            logger.warning("gmb_photo.uploads_deferred_restriction_unknown")
            return handled
        due = await GmbLocationPhotoRepository(session).list_claimable(
            now=utcnow(), limit=settings.gmb_location_photo_batch_size, exclude_location_ids=scope
        )
    if not due:
        return handled

    semaphore = asyncio.Semaphore(settings.gmb_location_photo_concurrency)

    async def _bounded(photo_id):
        async with semaphore:
            return await _run_one(photo_id, settings=settings, **deps)

    results = await asyncio.gather(*(_bounded(p) for p in due), return_exceptions=True)
    for photo_id, result in zip(due, results):
        if isinstance(result, BaseException):
            logger.exception("gmb_photo.item_crashed", extra={"photo_id": str(photo_id)}, exc_info=result)
        else:
            logger.info("gmb_photo.item_processed", extra={"photo_id": str(photo_id), "outcome": result})
    return handled + len(due)


async def run_forever() -> None:
    settings = get_settings()
    configure_gmb_logging(f"{settings.service_name}.location-photo-worker", settings.log_level)
    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=database.check_connection))
    logger.info(
        "gmb_location_photo_worker.started",
        extra={
            "enabled": settings.gmb_location_photos_enabled,
            "poll_interval_seconds": settings.gmb_location_photo_poll_interval_seconds,
            "batch_size": settings.gmb_location_photo_batch_size,
            "concurrency": settings.gmb_location_photo_concurrency,
            "claim_ttl_seconds": settings.gmb_location_photo_claim_ttl_seconds,
        },
    )
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _handle_sigterm() -> None:
        logger.info("gmb_location_photo_worker.sigterm_received")
        shutdown.set()

    loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)
    try:
        while not shutdown.is_set():
            try:
                processed = await run_once(settings=settings)
            except Exception:  # noqa: BLE001 - one bad pass must not kill the worker
                logger.exception("gmb_location_photo_worker.pass_failed")
                processed = 0
            if processed == 0:
                with contextlib.suppress(TimeoutError, asyncio.TimeoutError):  # noqa: UP041
                    await asyncio.wait_for(
                        shutdown.wait(), timeout=settings.gmb_location_photo_poll_interval_seconds
                    )
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await google_client.close()
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(run_forever())
