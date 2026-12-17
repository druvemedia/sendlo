"""One-off operational script: re-subscribes every already-connected
Instagram account to the current `settings.meta_webhook_fields`.

Subscription only happens automatically at OAuth connect/reconnect time
(`InstagramGraphClient.subscribe_account_webhooks`, called with whatever
`meta_webhook_fields` was configured *at that moment*). Adding "messages" to
the default (for WAIT_FOR_MESSAGE) only takes effect for future connects —
accounts already connected before this change need this script run once to
pick up the new field, same reasoning as `rebuild_capability_cache.py`/
`rebuild_instagram_status.py` for a config/logic change that predates
existing rows.

    python -m app.scripts.resubscribe_webhook_fields
"""

import asyncio
import sys

from app.core.config import get_settings
from app.db.session import database
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.services.graph_client import InstagramGraphClient
from sendlo_shared.logging import configure_logging, get_logger

logger = get_logger("instagram-service.resubscribe_webhook_fields")


async def resubscribe_all() -> tuple[int, int]:
    settings = get_settings()
    client = InstagramGraphClient(settings)
    succeeded = 0
    failed = 0

    try:
        async with database.session_scope() as session:
            accounts = await InstagramAccountRepository(session).list_all()
            for account in accounts:
                if not account.connected:
                    continue
                try:
                    ok = await client.subscribe_account_webhooks(access_token=account.access_token)
                except Exception:  # noqa: BLE001 - one account's failure must not stop the rest
                    logger.exception(
                        "resubscribe_webhook_fields.failed", extra={"instagram_account_id": str(account.id)}
                    )
                    failed += 1
                    continue

                if ok:
                    succeeded += 1
                    logger.info(
                        "resubscribe_webhook_fields.succeeded",
                        extra={"instagram_account_id": str(account.id), "fields": settings.meta_webhook_fields},
                    )
                else:
                    failed += 1
                    logger.warning(
                        "resubscribe_webhook_fields.rejected", extra={"instagram_account_id": str(account.id)}
                    )
    finally:
        await client.close()

    return succeeded, failed


async def main() -> int:
    succeeded, failed = await resubscribe_all()
    await database.dispose()

    print(f"Re-subscribed {succeeded} account(s); {failed} failed.")
    return 1 if failed else 0


if __name__ == "__main__":
    configure_logging("instagram-service.resubscribe_webhook_fields", "INFO", protect_credentials=True)
    sys.exit(asyncio.run(main()))
