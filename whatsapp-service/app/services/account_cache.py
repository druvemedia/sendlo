"""Writes the `whatsapp_account:by_phone_number_id:*` Redis mapping
webhook-service's outbox worker resolves incoming WhatsApp webhook events
against (see `sendlo_shared.cache.whatsapp_account`).

Same reasoning and shape as instagram-service's `app/services/account_cache.py`:
kept as one small function rather than inlined in `WhatsAppAccountService`
so every place that changes an account's cache-relevant state (today: just
connect/disconnect; a future token-refresh path would use it too) can't
drift out of sync with each other.

No TTL — this cache reflects *current* state and is rewritten explicitly on
every connect/disconnect, not left to expire (see instagram-service's own
module docstring for why a TTL here was tried and reverted: an account
left untouched between changes would otherwise silently drop out of Redis
with nothing to notice or refresh it).
"""

from app.models.whatsapp_account import WhatsAppAccount
from sendlo_shared.cache import WhatsAppAccountCacheEntry, whatsapp_account_cache_key
from sendlo_shared.redis import RedisClient


async def cache_account_mapping(redis_client: RedisClient, account: WhatsAppAccount) -> None:
    entry = WhatsAppAccountCacheEntry(
        user_id=str(account.user_id),
        whatsapp_account_id=str(account.id),
        connected=account.connected,
    )
    await redis_client.set_json(
        whatsapp_account_cache_key(account.phone_number_id),
        entry.model_dump(),
    )
