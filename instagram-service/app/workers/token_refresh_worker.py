"""Keeps Instagram Login long-lived access tokens alive.

Instagram Login tokens expire ~60 days after issuance and must be actively
refreshed before then — a genuinely new operational requirement introduced
by this migration. Under the old Facebook Login for Business flow, the
token actually stored was a Facebook Page access token, which is
effectively non-expiring in practice, so no such worker ever existed
(`InstagramGraphClient.refresh_long_lived_token` was dead code, never
called by anything).

Meta requires a token be at least 24h old before it can be refreshed, and a
refresh must happen before the 60-day expiry — this worker polls for
accounts whose token expires within `token_refresh_before_expiry_days` and
refreshes them, well inside that window on both sides.

Runs as its own process (see `__main__` below / the
`token-refresh-worker` service in docker-compose), separate from the API
process and every other worker — a slow Meta API call here must never
affect OAuth connects, comment automation, or DM delivery.
"""

import asyncio
import contextlib
from datetime import timedelta

import app.core.account_restriction as account_restriction
from app.core.config import Settings, get_settings
from app.core.graph_client import graph_client
from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.models.instagram_account import InstagramAccount
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.services.account_cache import cache_account_mapping
from sendlo_shared.event_bus import InstagramStatusChangedEvent
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("instagram-service.token_refresh_worker")


async def _refresh_one(account: InstagramAccount, *, account_repo: InstagramAccountRepository) -> None:
    try:
        new_token, expires_in = await graph_client.refresh_long_lived_token(
            current_token=account.access_token
        )
    except ExternalServiceException as exc:
        # A refresh can fail because the token was revoked (user removed
        # the app on Instagram's side) or genuinely aged out past the
        # refresh window. Either way, the stored token is no longer usable
        # — mark the account disconnected rather than silently leaving a
        # dead token in place, so the capability gate and automation engine
        # both see accurate state.
        logger.error(
            "token_refresh.failed",
            extra={"instagram_account_id": str(account.id), "error": str(exc)},
        )
        account.connected = False
        await account_repo.disconnect(account)
        await cache_account_mapping(redis_client, account)
        await event_publisher.publish(
            InstagramStatusChangedEvent(
                user_id=str(account.user_id), connected=False, token_expired=True
            )
        )
        return

    account.access_token = new_token
    account.token_expires_at = utcnow() + timedelta(seconds=expires_in) if expires_in is not None else None
    account.last_refreshed_at = utcnow()
    await account_repo.save(account)

    logger.info(
        "token_refresh.succeeded",
        extra={"instagram_account_id": str(account.id), "expires_in": expires_in},
    )
    await event_publisher.publish(
        InstagramStatusChangedEvent(user_id=str(account.user_id), connected=True, token_expired=False)
    )


async def run_once(*, settings: Settings | None = None) -> int:
    """Process one batch of accounts due a refresh. Returns how many were attempted.

    Split out from `run_forever` so tests can drive exactly one pass
    deterministically — same reasoning as every other worker's `run_once`.

    H1 / H-A (2026-11-24): a token refresh is a Meta call made on the owner's
    behalf, so a restricted owner's account (open deletion request, locked by a
    hard delete, or deleted within auth-service's tombstone window) is skipped —
    its credential is not renewed. Unknown restriction state skips the whole
    pass (fail closed: no Meta call). Skipped accounts are not counted, so they
    can't keep `run_forever` from sleeping.
    """
    settings = settings or get_settings()
    cutoff = utcnow() + timedelta(days=settings.token_refresh_before_expiry_days)

    restricted = await account_restriction.restriction_gate.restricted_set()
    if restricted is None:
        logger.warning("token_refresh.deferred_restriction_unknown")
        return 0

    async with database.session_scope() as session:
        account_repo = InstagramAccountRepository(session)
        due_accounts = await account_repo.get_by_token_expiring_before(cutoff)

        attempted = 0
        for account in due_accounts:
            if str(account.user_id) in restricted:
                logger.info("token_refresh.skipped_account_restricted", extra={"instagram_account_id": str(account.id)})
                continue
            await _refresh_one(account, account_repo=account_repo)
            attempted += 1

        return attempted


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.token-refresh-worker", settings.log_level)

    await rabbitmq_client.connect()
    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=rabbitmq_client.check_connection))
    logger.info(
        "token_refresh_worker.started",
        extra={"poll_interval": settings.token_refresh_poll_interval_seconds},
    )

    try:
        while True:
            processed = await run_once(settings=settings)
            if processed == 0:
                await asyncio.sleep(settings.token_refresh_poll_interval_seconds)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await rabbitmq_client.close()
        await redis_client.close()
        await graph_client.close()
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(run_forever())
