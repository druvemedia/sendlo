"""One-off, throwaway script: subscribes the real sendlo.app account to the
messaging_postbacks webhook field (in addition to its existing
comments,messages subscription), so we can capture a real button-tap
webhook payload for the interactive-buttons research. Not part of the app.
"""

import asyncio

from app.core.config import get_settings
from app.db.session import database
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.services.graph_client import InstagramGraphClient
from sendlo_shared.logging.privacy import install_log_privacy


async def main() -> None:
    settings = get_settings().model_copy(
        update={"meta_webhook_fields": "comments,messages,messaging_postbacks"}
    )

    async with database.session_scope() as session:
        account = await InstagramAccountRepository(session).get_by_instagram_user_id("17841443305397382")
        assert account is not None

        client = InstagramGraphClient(settings)
        try:
            result = await client.subscribe_account_webhooks(access_token=account.access_token)
            print(f"subscribe_account_webhooks result: {result}")
        finally:
            await client.close()

    await database.dispose()


if __name__ == "__main__":
    install_log_privacy()
    asyncio.run(main())
