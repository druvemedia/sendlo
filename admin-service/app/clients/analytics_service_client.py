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

from app.core.config import Settings
from sendlo_shared.exceptions import ExternalServiceException


class AnalyticsServiceClient:
    def __init__(self, settings: Settings) -> None:
        self._base_url = settings.analytics_service_url.rstrip("/")
        self._timeout = settings.service_call_timeout_seconds

    async def get(self, path: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(base_url=self._base_url, timeout=self._timeout) as client:
                response = await client.get(path, params=params)
        except httpx.HTTPError as exc:
            raise ExternalServiceException(f"Failed to reach analytics-service: {exc}") from exc

        if response.status_code >= 400:
            raise ExternalServiceException(f"analytics-service returned {response.status_code}")
        return response.json()
