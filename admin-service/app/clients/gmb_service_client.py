"""admin-service's client for gmb-service's admin-scoped endpoints — Sendlo
V1.1.3 account-deletion saga step `gmb-service` only (Google grant
revocation, all GMB rows, all three buckets' objects)."""

from typing import Any

from app.clients.service_client import ServiceClient
from app.core.config import Settings

# Google revocation + many object deletions can outlive the default timeout.
_PURGE_TIMEOUT_SECONDS = 120.0


class GmbServiceClient:
    def __init__(self, settings: Settings) -> None:
        self._client = ServiceClient(base_url=settings.gmb_service_url, settings=settings)

    async def purge_user(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        return await self._client.request(
            "DELETE", f"/api/v1/internal/users/{user_id}/purge",
            admin_user_id=admin_user_id, action_id=action_id, timeout=_PURGE_TIMEOUT_SECONDS,
        )
