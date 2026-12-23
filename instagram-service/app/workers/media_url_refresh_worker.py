"""Keeps `creator_media.media_url`/`thumbnail_url` current on a fixed
schedule.

Both fields are temporary, expiring Meta CDN URLs (confirmed against
Meta's current IG Media reference docs — `permalink` is unaffected, it's a
stable page link, never touched here). The normal incremental media sync
(`media_sync_service.py`) deliberately stops the moment it reaches a
`platform_media_id` it already knows about, so it only ever refreshes
*new* media — existing rows, including every one that predates this
worker, are never revisited by anything else. `media_url_refreshed_at`
being `NULL` (true for all pre-existing rows) counts as immediately due,
so this worker organically backfills them on its first pass — no separate
backfill script.

One Graph call per media item: the Instagram-Login media API surface has
no documented multi-ID batch-fetch endpoint (verified before choosing this
over batching — see `graph_client.get_media_url_fields`); cost is bounded
instead by `media_url_refresh_batch_size` per pass.

A failed refresh does NOT wait a full `media_url_refresh_interval_hours`
cycle like a success does — it's retried after the shorter, separately
configurable `media_url_refresh_failure_retry_minutes` instead, so a
transient Meta error (rate limit, timeout) doesn't leave a broken image
showing for up to a full day. It also isn't retried instantly (that would
turn one permanently-broken/deleted media item into a tight per-pass
retry loop hammering Meta — the exact failure mode `profile_refresh_worker`
already had to guard against once).

Runs as its own process (see `__main__` below / the
`media-url-refresh-worker` service in docker-compose), separate from every
other worker for the same reason they all are: a slow Meta API call here
must never affect OAuth connects, comment automation, or DM delivery.
"""

import asyncio
import contextlib
import uuid
from datetime import datetime, timedelta

from app.core.config import Settings, get_settings
import app.core.account_restriction as account_restriction
from app.core.graph_client import graph_client
from app.db.session import database
from app.models.creator_media import CreatorMedia
from app.models.instagram_account import InstagramAccount
from app.repositories.creator_media_repository import CreatorMediaRepository
from app.repositories.instagram_account_repository import InstagramAccountRepository
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.utils import utcnow
from sendlo_shared.worker_shutdown import run_worker, shutdown_requested, shutdown_sleep, until_shutdown

logger = get_logger("instagram-service.media_url_refresh_worker")


def _next_due_after_failure(*, settings: Settings) -> datetime:
    """Back-dates `media_url_refreshed_at` so the row falls due again after
    `media_url_refresh_failure_retry_minutes`, not a full
    `media_url_refresh_interval_hours` cycle — see module docstring.
    """
    interval = timedelta(hours=settings.media_url_refresh_interval_hours)
    retry_after = timedelta(minutes=settings.media_url_refresh_failure_retry_minutes)
    return utcnow() - interval + retry_after


async def _refresh_one(
    media: CreatorMedia,
    *,
    access_token: str,
    media_repo: CreatorMediaRepository,
    settings: Settings,
) -> None:
    try:
        fields = await graph_client.get_media_url_fields(
            media_id=media.platform_media_id, access_token=access_token
        )
    except ExternalServiceException as exc:
        logger.warning(
            "media_url_refresh.failed",
            extra={"creator_media_id": str(media.id), "error": str(exc)},
        )
        media.media_url_refreshed_at = _next_due_after_failure(settings=settings)
        await media_repo.save(media)
        return

    # thumbnail_url is only ever populated by Meta for VIDEO media — .get()
    # correctly leaves it None for IMAGE/CAROUSEL_ALBUM, same as sync does.
    media.media_url = fields.get("media_url")
    media.thumbnail_url = fields.get("thumbnail_url")
    media.media_url_refreshed_at = utcnow()
    await media_repo.save(media)

    logger.info("media_url_refresh.succeeded", extra={"creator_media_id": str(media.id)})


async def run_once(*, settings: Settings | None = None) -> int:
    """Process one batch of media due a URL refresh. Returns how many were
    attempted. Split out from `run_forever` so tests can drive exactly one
    pass deterministically — same reasoning as every other worker's `run_once`.
    """
    settings = settings or get_settings()
    cutoff = utcnow() - timedelta(hours=settings.media_url_refresh_interval_hours)

    # H1 / H-A (2026-11-24): every refresh is a Meta call with the owner's token. Unknown restriction state ->
    # nothing this pass (fail closed); a restricted owner's media is handled like a disconnected account's below.
    restricted = await account_restriction.restriction_gate.restricted_set()
    if restricted is None:
        logger.warning("media_url_refresh.deferred_restriction_unknown")
        return 0

    async with database.session_scope() as session:
        media_repo = CreatorMediaRepository(session)
        account_repo = InstagramAccountRepository(session)
        due_media = await media_repo.get_by_media_url_refresh_due(
            cutoff, limit=settings.media_url_refresh_batch_size
        )

        # Cache account lookups within this pass — a batch commonly
        # contains many items from the same account.
        accounts_by_id: dict[uuid.UUID, InstagramAccount | None] = {}
        for media in until_shutdown(due_media):
            account = accounts_by_id.get(media.instagram_account_id)
            if account is None:
                account = await account_repo.get_by_id(media.instagram_account_id)
                accounts_by_id[media.instagram_account_id] = account
            if account is None or not account.connected:
                # The connected account was disconnected/deleted since this
                # media was synced — nothing to refresh against. Still
                # advance the timestamp so this row doesn't stay perpetually
                # due (same anti-hot-loop reasoning as a failed Graph call).
                logger.info(
                    "media_url_refresh.skipped_disconnected_account",
                    extra={"creator_media_id": str(media.id)},
                )
                media.media_url_refreshed_at = _next_due_after_failure(settings=settings)
                await media_repo.save(media)
                continue
            if str(account.user_id) in restricted:
                # No Meta call for a restricted owner. Push the row back like a failure so it doesn't keep taking
                # batch slots from other accounts' media while the restriction lasts.
                logger.info("media_url_refresh.skipped_account_restricted", extra={"creator_media_id": str(media.id)})
                media.media_url_refreshed_at = _next_due_after_failure(settings=settings)
                await media_repo.save(media)
                continue
            await _refresh_one(
                media, access_token=account.access_token, media_repo=media_repo, settings=settings
            )

        return len(due_media)


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.media-url-refresh-worker", settings.log_level, protect_credentials=True)

    heartbeat_task = asyncio.create_task(run_heartbeat())
    logger.info(
        "media_url_refresh_worker.started",
        extra={"poll_interval": settings.media_url_refresh_poll_interval_seconds},
    )

    try:
        while not shutdown_requested():
            processed = await run_once(settings=settings)
            if processed == 0:
                await shutdown_sleep(settings.media_url_refresh_poll_interval_seconds)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await graph_client.close()
        await database.dispose()


if __name__ == "__main__":
    run_worker(run_forever)
