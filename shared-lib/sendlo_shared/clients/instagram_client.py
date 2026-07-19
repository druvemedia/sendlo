"""Typed client for automation-service (and anything else) to call instagram-service.

Only `send_dm` is declared here in Milestone 1 as the contract; the real
`POST /api/v1/send-dm` handler is built in Milestone 8. Keeping this in
shared-lib (rather than each caller hand-rolling an httpx call) is what
lets us change instagram-service's API surface in one place.
"""

from sendlo_shared.clients.base import BaseServiceClient


class InstagramServiceClient(BaseServiceClient):
    """Client for the endpoints instagram-service exposes to other services."""

    async def send_dm(
        self, *, instagram_account_id: str, recipient_instagram_id: str, message: str
    ) -> dict:
        """Ask instagram-service to send a DM. Implemented in Milestone 8."""
        return await self._request(
            "POST",
            "/api/v1/send-dm",
            json={
                "instagram_account_id": instagram_account_id,
                "recipient_instagram_id": recipient_instagram_id,
                "message": message,
            },
        )
