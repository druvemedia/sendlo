"""Milestone 10 operational recovery tool: republishes `CapabilityChangedEvent`
for every account in `auth.users`. Run manually
(`python -m app.workers.rebuild_capability_cache`) after a Redis data loss
(a flush, a restart without persistence, migrating instances) —
automation-service's `capability_cache_consumer` picks these back up the
same way it handles live updates, fully repopulating `capability:{user_id}`
without any service reaching into another's database or answering a
synchronous query.

This is a rare, manually-triggered operational action, not part of normal
request handling — there is no HTTP surface for it.
"""

import asyncio

from app.core.config import get_settings
from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.db.session import database
from app.repositories.user_identity_repository import UserIdentityRepository
from app.repositories.user_repository import UserRepository
from app.services.credentials import has_usable_credential
from sendlo_shared.event_bus import CapabilityChangedEvent
from sendlo_shared.logging import configure_logging, get_logger

logger = get_logger("auth-service.rebuild_capability_cache")


async def rebuild() -> int:
    settings = get_settings()
    configure_logging(
        f"{settings.service_name}.rebuild-capability-cache", settings.log_level, protect_credentials=True
    )

    await rabbitmq_client.connect()
    try:
        async with database.session_scope() as session:
            users = await UserRepository(session).list_all()
            # One batch query rather than one per user (see `has_usable_credential`).
            users_with_identities = await UserIdentityRepository(session).user_ids_with_any_identity()

        for user in users:
            await event_publisher.publish(
                CapabilityChangedEvent(
                    user_id=str(user.id),
                    email_verified=user.email_verified_at is not None,
                    phone_verified=user.phone_verified_at is not None,
                    has_credential=has_usable_credential(
                        user, has_linked_identity=user.id in users_with_identities
                    ),
                )
            )

        logger.info("rebuild_capability_cache.completed", extra={"user_count": len(users)})
        return len(users)
    finally:
        await rabbitmq_client.close()
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(rebuild())
