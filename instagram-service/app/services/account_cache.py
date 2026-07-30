"""Writes the `instagram_account:by_instagram_user_id:*` Redis mapping
webhook-service's outbox worker resolves incoming webhook events against
(see `sendlo_shared.cache.instagram_account`).

Three places can change an account's cache-relevant state — OAuth
connect/disconnect (`InstagramOAuthService`), the token refresh worker's
disconnect-on-refresh-failure path, and the manual rebuild script — kept
here once so those three can't drift out of sync with each other.

No TTL: this cache reflects *current* state and is rewritten explicitly on
every connect/disconnect/rebuild, exactly like its sibling
`instagram_status_cache_key` (also TTL-less). An earlier version of this
cache carried a 30-day TTL "as a safety net" — in practice that meant any
account left untouched for 30 days (no reconnect, no disconnect) would
silently drop out of Redis with nothing to notice or refresh it, and every
subsequent webhook for that account would fail with "No connected account
found" until someone happened to run the rebuild script. The rebuild
script below is the actual safety net now, same role as
`rebuild_instagram_status.py` for its sibling cache.
"""

from app.models.instagram_account import InstagramAccount
from sendlo_shared.cache import InstagramAccountCacheEntry, instagram_account_cache_key
from sendlo_shared.redis import RedisClient


async def cache_account_mapping(redis_client: RedisClient, account: InstagramAccount) -> None:
    entry = InstagramAccountCacheEntry(
        user_id=str(account.user_id),
        instagram_account_id=str(account.id),
        connected=account.connected,
    )
    await redis_client.set_json(
        instagram_account_cache_key(account.instagram_user_id),
        entry.model_dump(),
    )
