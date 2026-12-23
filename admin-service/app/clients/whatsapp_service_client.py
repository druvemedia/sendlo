"""admin-service's client for whatsapp-service's
`/api/v1/internal/users/{user_id}/purge` (Super Admin Control Plane
project, WhatsApp Core Feature Phase 1C). Mirrors `InstagramServiceClient`'s
purge-only shape exactly — whatsapp-service has no other admin-facing
internal surface yet.
"""

from typing import Any

from app.clients.service_client import ServiceClient
from app.core.config import Settings

_PURGE_TIMEOUT_SECONDS = 120.0  # the purge asks Meta to unsubscribe each WABA first (at most 30 s in total)


class WhatsAppServiceClient:
    def __init__(self, settings: Settings) -> None:
        self._client = ServiceClient(base_url=settings.whatsapp_service_url, settings=settings)

    # ------------------------------------------------------------------
    # User hard-delete saga (Super Admin Control Plane project) — see
    # `app/services/user_deletion_service.py`.
    # ------------------------------------------------------------------
    async def purge_user(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        return await self._client.request(
            "DELETE", f"/api/v1/internal/users/{user_id}/purge",
            admin_user_id=admin_user_id, action_id=action_id, timeout=_PURGE_TIMEOUT_SECONDS,
        )

    # Sendlo V1.1.3: read BEFORE whatsapp-service's own purge.
    async def list_phone_number_ids(self, *, admin_user_id: str, action_id: str, user_id: str) -> list[str]:
        result = await self._client.request(
            "GET", f"/api/v1/internal/users/{user_id}/phone-number-ids", admin_user_id=admin_user_id, action_id=action_id
        )
        return list(result["data"]["phone_number_ids"])
