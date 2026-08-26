"""Thin peer-service HTTP client for usage-service's `GET /internal/usage/
threshold-check` (Notification Platform project, Gate 6) — the "usage
threshold reached" scheduled check's source data. Same plain peer-read
shape as `AuthServiceClient`/`PaymentServiceClient`.
"""

import httpx

from app.core.config import Settings
from sendlo_shared.constants import REQUEST_ID_HEADER
from sendlo_shared.logging import get_current_request_id, get_logger

logger = get_logger("notification-service.usage_service_client")


class UsageServiceClient:
    def __init__(self, *, settings: Settings) -> None:
        self._base_url = settings.usage_service_url.rstrip("/")
        self._credential = settings.admin_service_credential
        self._timeout = settings.service_call_timeout_seconds

    async def list_usage_threshold_hits(self, *, threshold_percent: float) -> list[dict]:
        """Returns `[]` on any failure — never raises. Each item is usage-
        service's own `UsageThresholdHit` shape: `user_id`, `metric`,
        `used`, `limit`, `percent`, `period_start`."""
        headers = {"Authorization": f"Bearer {self._credential}"}
        request_id = get_current_request_id()
        if request_id:
            headers[REQUEST_ID_HEADER] = request_id
        try:
            async with httpx.AsyncClient(base_url=self._base_url, timeout=self._timeout) as client:
                response = await client.get(
                    "/api/v1/internal/usage/threshold-check",
                    params={"threshold_percent": threshold_percent},
                    headers=headers,
                )
        except httpx.HTTPError as exc:
            logger.warning("usage_service_client.unreachable", extra={"error": str(exc)})
            return []

        if response.status_code != 200:
            logger.warning(
                "usage_service_client.threshold_check_failed", extra={"status_code": response.status_code}
            )
            return []

        return response.json().get("data") or []
