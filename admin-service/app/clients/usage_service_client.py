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

    async def list_usage_threshold_hits(
        self, *, admin_user_id: str, action_id: str, threshold_percent: float = 80.0
    ) -> dict[str, Any]:
        """Notification Platform project, Gate 7: manual-campaign audience
        resolution's "usage/eligibility" filter — reuses the exact
        `GET /internal/usage/threshold-check` endpoint the notification-
        service scheduled poller already calls (Gate 6), unmodified.
        `metric` (if the admin wants one specific metric rather than any
        usage-type metric crossing the threshold) is filtered client-side
        against the response's own `metric` field — no new server-side
        query param was needed for that."""
        return await self._client.request(
            "GET", "/api/v1/internal/usage/threshold-check", admin_user_id=admin_user_id, action_id=action_id,
            params={"threshold_percent": threshold_percent},
        )

    async def get_platform_usage_history(
        self,
        *,
        admin_user_id: str,
        action_id: str,
        period: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict[str, Any]:
        """Super Admin Control Plane project, Part J — ledger-sourced daily
        trend, proxied straight through with no recomputation here."""
        params: dict[str, Any] = {}
        if period:
            params["period"] = period
        if date_from:
            params["date_from"] = date_from
        if date_to:
            params["date_to"] = date_to
        return await self._client.request(
            "GET",
            "/api/v1/internal/usage/platform/history",
            admin_user_id=admin_user_id,
            action_id=action_id,
            params=params,
        )

    # Sendlo V1.1.3 account-deletion saga step `usage-service`.
    async def purge_user(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        return await self._client.request(
            "DELETE", f"/api/v1/internal/users/{user_id}/purge", admin_user_id=admin_user_id, action_id=action_id
        )
