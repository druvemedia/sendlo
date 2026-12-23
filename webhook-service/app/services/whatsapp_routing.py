"""Resolves a WhatsApp `phone_number_id` to its Sendlo account through the Redis mapping whatsapp-service maintains
(`sendlo_shared.cache.whatsapp_account`). Used by the outbox worker and by the FAILED-event requeue, so both agree on
what "routable" means.
"""

from sendlo_shared.cache import WhatsAppAccountCacheEntry, whatsapp_account_cache_key
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient

logger = get_logger("webhook-service.whatsapp_routing")

# Suffixes of `events.last_error`, so the two very different causes stay distinguishable: an entry whatsapp-service
# will repair by itself, versus a number its owner disconnected.
REASON_MISSING = "(no routing entry)"
REASON_DISCONNECTED = "(account disconnected)"


async def read_routing_entry(
    redis_client: RedisClient, phone_number_id: str | None
) -> WhatsAppAccountCacheEntry | None:
    """The number's entry, connected or not. A Redis failure raises."""
    if phone_number_id is None:
        return None
    try:
        cached = await redis_client.get_json(whatsapp_account_cache_key(phone_number_id))
        return WhatsAppAccountCacheEntry.model_validate(cached) if cached is not None else None
    except ValueError:  # not JSON, or not this shape: whatsapp-service overwrites it at its next reconciliation
        logger.warning("whatsapp_routing.unreadable_entry")
        return None


async def resolve_whatsapp_account(
    redis_client: RedisClient, phone_number_id: str | None
) -> tuple[WhatsAppAccountCacheEntry | None, str]:
    """`(entry, "")` when routable, otherwise `(None, reason)`. A Redis failure raises."""
    entry = await read_routing_entry(redis_client, phone_number_id)
    if entry is None:
        return None, REASON_MISSING
    return (entry, "") if entry.connected else (None, REASON_DISCONNECTED)
