"""admin-service's client for analytics-service's `/platform-analytics/*`.

No service credential attached — those routes are already only reachable
from inside the Docker network (no public nginx location) and are
deliberately unauthenticated in-service, per
`analytics-service/app/api/v1/platform_analytics.py`'s own docstring: this
service consumes them exactly as any other internal caller would, and does
not need to prove its identity to analytics-service (analytics-service
doesn't know what an "admin" is, by design).
"""

from typing import Any

import httpx

from app.clients.service_client import ServiceClient
from app.core.config import Settings
from sendlo_shared.exceptions import ExternalServiceException


_PURGE_TIMEOUT_SECONDS = 120.0  # Sendlo V1.1.3: cleanup calls (provider + object storage) outlive the default


class AnalyticsServiceClient:
    def __init__(self, settings: Settings) -> None:
        self._base_url = settings.analytics_service_url.rstrip("/")
        self._timeout = settings.service_call_timeout_seconds
        self._service = ServiceClient(base_url=settings.analytics_service_url, settings=settings)

    async def get(self, path: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(base_url=self._base_url, timeout=self._timeout) as client:
                response = await client.get(path, params=params)
        except httpx.HTTPError as exc:
            raise ExternalServiceException(f"Failed to reach analytics-service: {exc}") from exc

        if response.status_code >= 400:
            raise ExternalServiceException(f"analytics-service returned {response.status_code}")
        return response.json()

    # Sendlo V1.1.3 account-deletion saga step `analytics-service` — the one
    # credentialed call into analytics-service, so it uses the shared
    # authenticated `ServiceClient` rather than the read helper above.
    async def purge_user(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        return await self._service.request(
            "DELETE", f"/api/v1/internal/users/{user_id}/purge",
            admin_user_id=admin_user_id, action_id=action_id, timeout=_PURGE_TIMEOUT_SECONDS,
        )
