"""admin-service's client for automation-service's
`/api/v1/internal/automations/*` (Super Admin Control Plane project).
automation-service had zero admin-service integration before this project
— same `ADMIN_SERVICE_CREDENTIAL`-gated shape as every other internal
client here, not a new pattern.
"""

from typing import Any

from app.clients.service_client import ServiceClient
from app.core.config import Settings


class AutomationServiceClient:
    def __init__(self, settings: Settings) -> None:
        self._client = ServiceClient(base_url=settings.automation_service_url, settings=settings)

    async def get_summary(self, *, admin_user_id: str, action_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", "/api/v1/internal/automations/summary", admin_user_id=admin_user_id, action_id=action_id
        )

    async def list_automations(
        self, *, admin_user_id: str, action_id: str, page: int, page_size: int, enabled: bool | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "page_size": page_size}
        if enabled is not None:
            params["enabled"] = enabled
        return await self._client.request(
            "GET", "/api/v1/internal/automations", admin_user_id=admin_user_id, action_id=action_id, params=params
        )

    async def get_automation(self, *, admin_user_id: str, action_id: str, automation_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET",
            f"/api/v1/internal/automations/{automation_id}",
            admin_user_id=admin_user_id,
            action_id=action_id,
        )

    # ------------------------------------------------------------------
    # User hard-delete saga (Super Admin Control Plane project) — see
    # `app/services/user_deletion_service.py`.
    # ------------------------------------------------------------------
    async def purge_user(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        return await self._client.request(
            "DELETE", f"/api/v1/internal/users/{user_id}/purge",
            admin_user_id=admin_user_id, action_id=action_id,
        )
