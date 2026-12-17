"""Operational recovery tool: rewrites `instagram_account:by_instagram_user_id:*`
(see `app/services/account_cache.py`) for every row in
`instagram.instagram_accounts`. Run manually
(`python -m app.workers.rebuild_instagram_account_cache`) after a Redis
data loss, or after discovering an account's mapping is missing/stale for
any other reason (e.g. an out-of-band `flushdb` against a shared Redis
instance — see the incident this script was written for).

Exact same role as `rebuild_instagram_status.py` for its sibling cache;
this one didn't exist before, which is why that particular class of
incident had no self-healing path. This is a rare, manually-triggered
operational action, not part of normal request handling — there is no
HTTP surface for it.
"""

import asyncio

from app.core.config import get_settings
from app.core.redis import redis_client
from app.db.session import database
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.services.account_cache import cache_account_mapping
from sendlo_shared.logging import configure_logging, get_logger

logger = get_logger("instagram-service.rebuild_instagram_account_cache")


async def rebuild() -> int:
    settings = get_settings()
    configure_logging(
        f"{settings.service_name}.rebuild-instagram-account-cache", settings.log_level, protect_credentials=True
    )

    try:
        async with database.session_scope() as session:
            accounts = await InstagramAccountRepository(session).list_all()

        for account in accounts:
            await cache_account_mapping(redis_client, account)

        logger.info("rebuild_instagram_account_cache.completed", extra={"account_count": len(accounts)})
        return len(accounts)
    finally:
        await redis_client.close()
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(rebuild())
