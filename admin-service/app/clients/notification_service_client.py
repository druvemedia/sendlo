"""admin-service's client for notification-service's `/api/v1/internal/*`
(Notification Platform project, Gate 2) — templates/versions, rules,
deliveries. Same `ADMIN_SERVICE_CREDENTIAL`-gated shape as every other
`*ServiceClient` in this file's package.
"""

from typing import Any

from app.clients.service_client import ServiceClient
from app.core.config import Settings


class NotificationServiceClient:
    def __init__(self, settings: Settings) -> None:
        self._client = ServiceClient(base_url=settings.notification_service_url, settings=settings)

    # ------------------------------------------------------------------
    # Templates / versions
    # ------------------------------------------------------------------
    async def list_templates(
        self, *, admin_user_id: str, action_id: str, page: int, page_size: int,
        category: str | None = None, channel: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "page_size": page_size}
        if category:
            params["category"] = category
        if channel:
            params["channel"] = channel
        return await self._client.request(
            "GET", "/api/v1/internal/templates", admin_user_id=admin_user_id, action_id=action_id, params=params
        )

    async def get_template(self, *, admin_user_id: str, action_id: str, template_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", f"/api/v1/internal/templates/{template_id}", admin_user_id=admin_user_id, action_id=action_id
        )

    async def create_template(self, *, admin_user_id: str, action_id: str, template: dict[str, Any]) -> dict[str, Any]:
        return await self._client.request(
            "POST", "/api/v1/internal/templates", admin_user_id=admin_user_id, action_id=action_id, json=template
        )

    async def list_versions(self, *, admin_user_id: str, action_id: str, template_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", f"/api/v1/internal/templates/{template_id}/versions",
            admin_user_id=admin_user_id, action_id=action_id,
        )

    async def create_version(
        self, *, admin_user_id: str, action_id: str, template_id: str, content: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._client.request(
            "POST", f"/api/v1/internal/templates/{template_id}/versions",
            admin_user_id=admin_user_id, action_id=action_id, json={"content": content},
        )

    async def publish_version(
        self, *, admin_user_id: str, action_id: str, template_id: str, version_id: str
    ) -> dict[str, Any]:
        return await self._client.request(
            "POST", f"/api/v1/internal/templates/{template_id}/versions/{version_id}/publish",
            admin_user_id=admin_user_id, action_id=action_id,
        )

    async def rollback_version(
        self, *, admin_user_id: str, action_id: str, template_id: str, version_id: str
    ) -> dict[str, Any]:
        return await self._client.request(
            "POST", f"/api/v1/internal/templates/{template_id}/versions/{version_id}/rollback",
            admin_user_id=admin_user_id, action_id=action_id,
        )

    async def preview_template(
        self, *, admin_user_id: str, action_id: str, template_id: str, version_id: str | None, variables: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._client.request(
            "POST", f"/api/v1/internal/templates/{template_id}/preview",
            admin_user_id=admin_user_id, action_id=action_id,
            json={"version_id": version_id, "variables": variables},
        )

    async def test_send_template(
        self, *, admin_user_id: str, action_id: str, template_id: str, to_email: str, variables: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._client.request(
            "POST", f"/api/v1/internal/templates/{template_id}/test-send",
            admin_user_id=admin_user_id, action_id=action_id,
            json={"to_email": to_email, "variables": variables},
        )

    # ------------------------------------------------------------------
    # Rules
    # ------------------------------------------------------------------
    async def list_rules(
        self, *, admin_user_id: str, action_id: str, page: int, page_size: int,
        trigger_type: str | None = None, enabled: bool | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "page_size": page_size}
        if trigger_type:
            params["trigger_type"] = trigger_type
        if enabled is not None:
            params["enabled"] = enabled
        return await self._client.request(
            "GET", "/api/v1/internal/rules", admin_user_id=admin_user_id, action_id=action_id, params=params
        )

    async def get_rule(self, *, admin_user_id: str, action_id: str, rule_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", f"/api/v1/internal/rules/{rule_id}", admin_user_id=admin_user_id, action_id=action_id
        )

    async def create_rule(self, *, admin_user_id: str, action_id: str, rule: dict[str, Any]) -> dict[str, Any]:
        return await self._client.request(
            "POST", "/api/v1/internal/rules", admin_user_id=admin_user_id, action_id=action_id, json=rule
        )

    async def update_rule(
        self, *, admin_user_id: str, action_id: str, rule_id: str, changes: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._client.request(
            "PATCH", f"/api/v1/internal/rules/{rule_id}", admin_user_id=admin_user_id, action_id=action_id, json=changes
        )

    # ------------------------------------------------------------------
    # Deliveries
    # ------------------------------------------------------------------
    async def list_deliveries(
        self, *, admin_user_id: str, action_id: str, page: int, page_size: int,
        status: str | None = None, channel: str | None = None, notification_key: str | None = None,
        recipient_user_id: str | None = None, campaign_id: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "page_size": page_size}
        if status:
            params["status"] = status
        if channel:
            params["channel"] = channel
        if notification_key:
            params["notification_key"] = notification_key
        if recipient_user_id:
            params["recipient_user_id"] = recipient_user_id
        if campaign_id:
            params["campaign_id"] = campaign_id
        return await self._client.request(
            "GET", "/api/v1/internal/deliveries", admin_user_id=admin_user_id, action_id=action_id, params=params
        )

    async def get_delivery(self, *, admin_user_id: str, action_id: str, delivery_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", f"/api/v1/internal/deliveries/{delivery_id}", admin_user_id=admin_user_id, action_id=action_id
        )

    async def retry_delivery(self, *, admin_user_id: str, action_id: str, delivery_id: str) -> dict[str, Any]:
        return await self._client.request(
            "POST", f"/api/v1/internal/deliveries/{delivery_id}/retry",
            admin_user_id=admin_user_id, action_id=action_id,
        )

    # ------------------------------------------------------------------
    # Campaigns (Gate 7) — admin-service has already resolved the
    # audience by the time `create_campaign` is called; see
    # `NotificationCampaignService`'s own module docstring in
    # notification-service for why audience resolution isn't done there.
    # ------------------------------------------------------------------
    async def list_campaigns(
        self, *, admin_user_id: str, action_id: str, page: int, page_size: int, status: str | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "page_size": page_size}
        if status:
            params["status"] = status
        return await self._client.request(
            "GET", "/api/v1/internal/campaigns", admin_user_id=admin_user_id, action_id=action_id, params=params
        )

    async def get_campaign(self, *, admin_user_id: str, action_id: str, campaign_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", f"/api/v1/internal/campaigns/{campaign_id}", admin_user_id=admin_user_id, action_id=action_id
        )

    async def create_campaign(self, *, admin_user_id: str, action_id: str, campaign: dict[str, Any]) -> dict[str, Any]:
        return await self._client.request(
            "POST", "/api/v1/internal/campaigns", admin_user_id=admin_user_id, action_id=action_id, json=campaign
        )

    async def send_campaign(self, *, admin_user_id: str, action_id: str, campaign_id: str) -> dict[str, Any]:
        return await self._client.request(
            "POST", f"/api/v1/internal/campaigns/{campaign_id}/send",
            admin_user_id=admin_user_id, action_id=action_id,
        )

    async def cancel_campaign(self, *, admin_user_id: str, action_id: str, campaign_id: str) -> dict[str, Any]:
        return await self._client.request(
            "POST", f"/api/v1/internal/campaigns/{campaign_id}/cancel",
            admin_user_id=admin_user_id, action_id=action_id,
        )

    # ------------------------------------------------------------------
    # Dashboard / analytics / health (Gate 8)
    # ------------------------------------------------------------------
    async def get_dashboard_overview(self, *, admin_user_id: str, action_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", "/api/v1/internal/dashboard/overview", admin_user_id=admin_user_id, action_id=action_id
        )

    async def get_channel_stats(
        self, *, admin_user_id: str, action_id: str, date_from: str | None = None, date_to: str | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if date_from:
            params["date_from"] = date_from
        if date_to:
            params["date_to"] = date_to
        return await self._client.request(
            "GET", "/api/v1/internal/dashboard/channels", admin_user_id=admin_user_id, action_id=action_id,
            params=params,
        )

    async def get_health(self, *, admin_user_id: str, action_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", "/api/v1/internal/dashboard/health", admin_user_id=admin_user_id, action_id=action_id
        )

    # ------------------------------------------------------------------
    # User notification-preference / device-token visibility (Gate 8)
    # ------------------------------------------------------------------
    async def get_user_preferences(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", f"/api/v1/internal/users/{user_id}/preferences", admin_user_id=admin_user_id, action_id=action_id
        )

    async def list_user_device_tokens(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", f"/api/v1/internal/users/{user_id}/device-tokens",
            admin_user_id=admin_user_id, action_id=action_id,
        )

    # ------------------------------------------------------------------
    # User hard-delete saga (Gate 9) — one step of admin-service's
    # cross-service purge, same shape as `AutomationServiceClient.purge_
    # user`/`InstagramServiceClient.purge_user`.
    # ------------------------------------------------------------------
    async def purge_user(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        return await self._client.request(
            "DELETE", f"/api/v1/internal/users/{user_id}/purge",
            admin_user_id=admin_user_id, action_id=action_id,
        )
