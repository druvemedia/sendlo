"""admin-service's client for instagram-service's
`/api/v1/internal/instagram-accounts/*` (Super Admin Control Plane
project). instagram-service had zero admin-service integration before
this project — same `ADMIN_SERVICE_CREDENTIAL`-gated shape as every other
internal client here.
"""

from typing import Any

from app.clients.service_client import ServiceClient
from app.core.config import Settings


class InstagramServiceClient:
    def __init__(self, settings: Settings) -> None:
        self._client = ServiceClient(base_url=settings.instagram_service_url, settings=settings)

    async def get_summary(self, *, admin_user_id: str, action_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", "/api/v1/internal/instagram-accounts/summary", admin_user_id=admin_user_id, action_id=action_id
        )

    async def list_accounts(
        self, *, admin_user_id: str, action_id: str, page: int, page_size: int, connected: bool | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "page_size": page_size}
        if connected is not None:
            params["connected"] = connected
        return await self._client.request(
            "GET",
            "/api/v1/internal/instagram-accounts",
            admin_user_id=admin_user_id,
            action_id=action_id,
            params=params,
        )

    async def get_account(self, *, admin_user_id: str, action_id: str, account_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET",
            f"/api/v1/internal/instagram-accounts/{account_id}",
            admin_user_id=admin_user_id,
            action_id=action_id,
        )

    # ------------------------------------------------------------------
    # User hard-delete saga (Super Admin Control Plane project) — see
    # `app/services/user_deletion_service.py`.
    # ------------------------------------------------------------------
    async def purge_user(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        return await self._client.request(
            "DELETE", f"/api/v1/internal/users/{user_id}/purge", admin_user_id=admin_user_id, action_id=action_id
        )

    # Sendlo V1.1.3: read BEFORE instagram-service's own purge (the worker
    # orders it so) — the ids webhook-service needs to delete raw events.
    async def list_instagram_user_ids(self, *, admin_user_id: str, action_id: str, user_id: str) -> list[str]:
        result = await self._client.request(
            "GET", f"/api/v1/internal/users/{user_id}/instagram-user-ids", admin_user_id=admin_user_id, action_id=action_id
        )
        return list(result["data"]["instagram_user_ids"])
