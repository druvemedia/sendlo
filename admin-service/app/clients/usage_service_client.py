"""admin-service's client for usage-service's `/api/v1/internal/usage/*`
(Usage & Limits Tracking, Phase 10). Same `ADMIN_SERVICE_CREDENTIAL`-gated
shape as `PaymentServiceClient` — usage-service holds per-user usage data,
same sensitivity class as subscription/payment data, so it gets the same
credential-gated treatment rather than analytics-service's unauthenticated
`platform-analytics` posture.
"""

from typing import Any

from app.clients.service_client import ServiceClient
from app.core.config import Settings


class UsageServiceClient:
    def __init__(self, settings: Settings) -> None:
        self._client = ServiceClient(base_url=settings.usage_service_url, settings=settings)

    async def get_user_usage(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", f"/api/v1/internal/usage/{user_id}", admin_user_id=admin_user_id, action_id=action_id
        )

    async def get_platform_usage(self, *, admin_user_id: str, action_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", "/api/v1/internal/usage/platform", admin_user_id=admin_user_id, action_id=action_id
        )
