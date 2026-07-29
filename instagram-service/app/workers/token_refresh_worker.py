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
from datetime import timedelta

from app.core.config import Settings, get_settings
from app.core.graph_client import graph_client
from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.models.instagram_account import InstagramAccount
from app.repositories.instagram_account_repository import InstagramAccountRepository
from sendlo_shared.cache import InstagramAccountCacheEntry, instagram_account_cache_key
from sendlo_shared.event_bus import InstagramStatusChangedEvent
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("instagram-service.token_refresh_worker")

ACCOUNT_CACHE_TTL_SECONDS = 30 * 24 * 60 * 60


async def _cache_account_mapping(account: InstagramAccount) -> None:
    """Same contract as `InstagramOAuthService._cache_account_mapping` —
    duplicated here (not imported) since that method lives on a
    request-scoped service class; this worker only ever needs to update
    the `connected` flag on a failed refresh.
    """
    entry = InstagramAccountCacheEntry(
        user_id=str(account.user_id),
        instagram_account_id=str(account.id),
        connected=account.connected,
    )
    await redis_client.set_json(
        instagram_account_cache_key(account.instagram_user_id),
        entry.model_dump(),
        ttl_seconds=ACCOUNT_CACHE_TTL_SECONDS,
    )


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
        await _cache_account_mapping(account)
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
    """
    settings = settings or get_settings()
    cutoff = utcnow() + timedelta(days=settings.token_refresh_before_expiry_days)

    async with database.session_scope() as session:
        account_repo = InstagramAccountRepository(session)
        due_accounts = await account_repo.get_by_token_expiring_before(cutoff)

        for account in due_accounts:
            await _refresh_one(account, account_repo=account_repo)

        return len(due_accounts)


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.token-refresh-worker", settings.log_level)

    await rabbitmq_client.connect()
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
        await rabbitmq_client.close()
        await redis_client.close()
        await graph_client.close()
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(run_forever())
