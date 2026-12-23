"""Repairs `whatsapp_account:by_phone_number_id:*` from the database right now:

    python -m app.workers.rebuild_whatsapp_account_cache

The inbound consumer already does this every minute; use this when that process is down or the wait matters. Safe to
run at any time and more than once. Afterwards, events webhook-service already marked FAILED can be put back with its
`POST /api/v1/internal/events/whatsapp/requeue`.
"""

import asyncio

from app.core.config import get_settings
from app.core.redis import redis_client
from app.db.session import database
from app.services.account_cache import reconcile_account_cache
from sendlo_shared.logging import configure_logging, get_logger

logger = get_logger("whatsapp-service.rebuild_whatsapp_account_cache")


async def rebuild() -> dict[str, int]:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.rebuild-whatsapp-account-cache", settings.log_level, protect_credentials=True)
    try:
        result = await reconcile_account_cache(database, redis_client)
        logger.info("rebuild_whatsapp_account_cache.completed", extra=result)
        return result
    finally:
        await redis_client.close()
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(rebuild())
