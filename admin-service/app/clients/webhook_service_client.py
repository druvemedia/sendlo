"""admin-service's client for webhook-service — Sendlo V1.1.3 account-
deletion saga step `webhook-service`. webhook-service does not know Sendlo
user ids, only the receiving Meta account ids, which the caller resolves."""

from typing import Any

from app.clients.service_client import ServiceClient
from app.core.config import Settings


class WebhookServiceClient:
    def __init__(self, settings: Settings) -> None:
        self._client = ServiceClient(base_url=settings.webhook_service_url, settings=settings)

    async def purge_events(
        self, *, admin_user_id: str, action_id: str, instagram_user_ids: list[str], whatsapp_phone_number_ids: list[str]
    ) -> dict[str, Any]:
        return await self._client.request(
            "POST", "/api/v1/internal/events/purge",
            admin_user_id=admin_user_id, action_id=action_id,
            json={"instagram_user_ids": instagram_user_ids, "whatsapp_phone_number_ids": whatsapp_phone_number_ids},
        )
