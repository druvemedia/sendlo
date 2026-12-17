"""Throwaway experiment, NOT part of the app: calls the real Private Reply
endpoint (recipient: {comment_id: ...}) with a quick_replies array attached,
to settle definitively whether Meta accepts interactive content on that
specific endpoint (vs the Send API, which is already confirmed to support
it). Prints Meta's raw HTTP response verbatim - no interpretation, no
fallback, no silent retry.
"""

import asyncio

import httpx

from app.core.config import get_settings
from app.db.session import database
from app.repositories.instagram_account_repository import InstagramAccountRepository
from sendlo_shared.logging.privacy import REDACTED, install_log_privacy, redact

COMMENT_ID = "17961873825172382"


async def main() -> None:
    settings = get_settings()

    async with database.session_scope() as session:
        account = await InstagramAccountRepository(session).get_by_instagram_user_id("17841443305397382")
        assert account is not None
        access_token = account.access_token
        instagram_user_id = account.instagram_user_id

    body = {
        "recipient": {"comment_id": COMMENT_ID},
        "message": {
            "text": "Pick one:",
            "quick_replies": [
                {"content_type": "text", "title": "Get Guide", "payload": "get_guide"},
                {"content_type": "text", "title": "Pricing", "payload": "pricing"},
            ],
        },
    }

    async with httpx.AsyncClient(base_url=settings.meta_graph_api_base_url, timeout=15.0) as client:
        response = await client.post(
            f"/{instagram_user_id}/messages",
            params={"access_token": access_token},
            json=body,
        )

    print(f"HTTP status: {response.status_code}")
    print(f"Response body: {redact(response.text.replace(access_token, REDACTED))}")

    await database.dispose()


if __name__ == "__main__":
    install_log_privacy()
    asyncio.run(main())
