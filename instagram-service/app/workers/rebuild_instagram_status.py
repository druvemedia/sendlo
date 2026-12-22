"""Milestone 10 operational recovery tool: republishes
`InstagramStatusChangedEvent` for every row in `instagram.instagram_accounts`.
Run manually (`python -m app.workers.rebuild_instagram_status`) after a
Redis data loss — automation-service's `capability_cache_consumer` picks
these back up the same way it handles live updates, fully repopulating
`instagram_status:{user_id}` without any service reaching into another's
database or answering a synchronous query.

This is a rare, manually-triggered operational action, not part of normal
request handling — there is no HTTP surface for it.
"""

import asyncio
from datetime import datetime, timezone

from app.core.config import get_settings
from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.db.session import database
from app.repositories.instagram_account_repository import InstagramAccountRepository
from sendlo_shared.event_bus import InstagramStatusChangedEvent
from sendlo_shared.logging import configure_logging, get_logger

logger = get_logger("instagram-service.rebuild_instagram_status")


async def rebuild() -> int:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.rebuild-instagram-status", settings.log_level, protect_credentials=True)

    await rabbitmq_client.connect()
    try:
        async with database.session_scope() as session:
            accounts = await InstagramAccountRepository(session).list_all()

        for account in accounts:
            token_expired = (
                account.token_expires_at is not None
                and account.token_expires_at <= datetime.now(timezone.utc)
            )
            await event_publisher.publish(
                InstagramStatusChangedEvent(
                    user_id=str(account.user_id),
                    connected=account.connected,
                    token_expired=token_expired,
                    # Unified Notifications Phase 1: a replay of current state, never a change to notify about.
                    instagram_account_id=str(account.id),
                    username=account.username,
                    reason="rebuild",
                )
            )

        logger.info("rebuild_instagram_status.completed", extra={"account_count": len(accounts)})
        return len(accounts)
    finally:
        await rabbitmq_client.close()
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(rebuild())
