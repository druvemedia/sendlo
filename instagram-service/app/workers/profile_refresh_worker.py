"""Keeps connected accounts' profile data (picture, followers, bio, etc.)
current on a fixed schedule.

Deliberately separate from `token_refresh_worker`: token refresh is driven
by Meta's 60-day token expiry, profile refresh by a fixed cadence
(`profile_refresh_interval_hours`) — conflating the two would mean profile
data only updates whenever the token happens to need renewing, which for a
healthy account can be ~50 days between refreshes.

A failed profile fetch is not treated as a sign the account itself is
broken (unlike a failed *token* refresh) — it's logged and retried on the
next scheduled cycle, same as a success. `profile_refreshed_at` advances
either way: a permanently-failing account (revoked token, deleted account,
anything) must NOT stay perpetually "due," or `run_once` never returns 0
and `run_forever`'s `if processed == 0: sleep()` branch never fires —
turning one broken account into a tight, backoff-free retry loop hammering
Meta's API every pass. Confirmed live: without this, stale test-fixture
accounts with invalid tokens caused exactly that loop.

Runs as its own process (see `__main__` below / the
`profile-refresh-worker` service in docker-compose), separate from every
other worker for the same reason they're all separated: a slow Meta API
call here must never affect OAuth connects, comment automation, or DM
delivery.
"""

import asyncio
import contextlib
from datetime import timedelta

import app.core.account_restriction as account_restriction
from app.core.config import Settings, get_settings
from app.core.graph_client import graph_client
from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.db.session import database
from app.models.instagram_account import InstagramAccount
from app.repositories.instagram_account_repository import InstagramAccountRepository
from sendlo_shared.event_bus import InstagramAccountProfileSnapshotEvent
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.utils import utcnow
from sendlo_shared.worker_shutdown import run_worker, shutdown_requested, shutdown_sleep, until_shutdown

logger = get_logger("instagram-service.profile_refresh_worker")


async def _refresh_one(account: InstagramAccount, *, account_repo: InstagramAccountRepository) -> None:
    try:
        details = await graph_client.get_instagram_account_details(access_token=account.access_token)
    except ExternalServiceException as exc:
        logger.warning(
            "profile_refresh.failed",
            extra={"instagram_account_id": str(account.id), "error": str(exc)},
        )
        # Still advance the timestamp — see the module docstring for why a
        # permanently-failing account must not stay perpetually "due".
        account.profile_refreshed_at = utcnow()
        await account_repo.save(account)
        return

    account.username = details.get("username")
    account.account_type = details.get("account_type")
    account.name = details.get("name")
    account.profile_picture_url = details.get("profile_picture_url")
    account.followers_count = details.get("followers_count")
    account.media_count = details.get("media_count")
    account.biography = details.get("biography")
    account.website = details.get("website")
    account.profile_refreshed_at = utcnow()
    await account_repo.save(account)

    # Analytics Platform, Phase 2: instagram-service itself only ever keeps
    # the *current* followers_count/media_count (overwritten in place above)
    # — this is the one event that lets a consumer build follower-growth
    # history without a new table here. Published only on success: a failed
    # refresh (see the `except` branch below) hasn't actually changed either
    # value, so there's nothing new worth snapshotting.
    await event_publisher.publish(
        InstagramAccountProfileSnapshotEvent(
            user_id=str(account.user_id),
            instagram_account_id=str(account.id),
            followers_count=account.followers_count,
            media_count=account.media_count,
        )
    )

    logger.info("profile_refresh.succeeded", extra={"instagram_account_id": str(account.id)})


async def run_once(*, settings: Settings | None = None) -> int:
    """Process one batch of accounts due a profile refresh. Returns how many
    were attempted. Split out from `run_forever` so tests can drive exactly
    one pass deterministically — same reasoning as every other worker's `run_once`.

    H1 / H-A (2026-11-24): a profile fetch is a Meta call with the owner's token,
    so restricted owners are skipped (not counted, so they can't keep the worker
    from sleeping) and unknown restriction state skips the pass (fail closed).
    """
    settings = settings or get_settings()
    cutoff = utcnow() - timedelta(hours=settings.profile_refresh_interval_hours)

    restricted = await account_restriction.restriction_gate.restricted_set()
    if restricted is None:
        logger.warning("profile_refresh.deferred_restriction_unknown")
        return 0

    async with database.session_scope() as session:
        account_repo = InstagramAccountRepository(session)
        due_accounts = await account_repo.get_by_profile_refresh_due(cutoff)

        attempted = 0
        for account in until_shutdown(due_accounts):
            if str(account.user_id) in restricted:
                logger.info("profile_refresh.skipped_account_restricted", extra={"instagram_account_id": str(account.id)})
                continue
            await _refresh_one(account, account_repo=account_repo)
            attempted += 1

        return attempted


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.profile-refresh-worker", settings.log_level, protect_credentials=True)

    await rabbitmq_client.connect()
    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=rabbitmq_client.check_connection))
    logger.info(
        "profile_refresh_worker.started",
        extra={"poll_interval": settings.profile_refresh_poll_interval_seconds},
    )

    try:
        while not shutdown_requested():
            processed = await run_once(settings=settings)
            if processed == 0:
                await shutdown_sleep(settings.profile_refresh_poll_interval_seconds)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await rabbitmq_client.close()
        await graph_client.close()
        await database.dispose()


if __name__ == "__main__":
    run_worker(run_forever)
