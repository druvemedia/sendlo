"""Thin peer-service HTTP client for payment-service's `GET /internal/
subscriptions/expiring-soon` (Notification Platform project, Gate 6) — the
"subscription expiring soon" scheduled check's source data. Same plain
peer-read shape as `AuthServiceClient` (Gate 2): a fresh `httpx.AsyncClient`
per call, `build_service_auth_dependency`-gated on the far end, never
routed through admin-service.

Deliberately minimal: a network failure or non-2xx both just mean "no
results this poll tick" — the next tick tries again; there is no partial-
result or retry state to track here (unlike a delivery row, nothing was
ever created for this poll attempt to begin with).
"""

import httpx

from app.core.config import Settings
from sendlo_shared.constants import REQUEST_ID_HEADER
from sendlo_shared.logging import get_current_request_id, get_logger

logger = get_logger("notification-service.payment_service_client")


class PaymentServiceClient:
    def __init__(self, *, settings: Settings) -> None:
        self._base_url = settings.payment_service_url.rstrip("/")
        self._credential = settings.admin_service_credential
        self._timeout = settings.service_call_timeout_seconds

    async def list_subscriptions_expiring_soon(self, *, within_days: int) -> list[dict]:
        """Returns `[]` on any failure (network error, non-2xx) — never
        raises. Each item has `user_id`, `id` (subscription id), `status`,
        `current_period_end`, `plan_id` (payment-service's own
        `InternalSubscriptionResponse` shape)."""
        headers = {"Authorization": f"Bearer {self._credential}"}
        request_id = get_current_request_id()
        if request_id:
            headers[REQUEST_ID_HEADER] = request_id
        try:
            async with httpx.AsyncClient(base_url=self._base_url, timeout=self._timeout) as client:
                response = await client.get(
                    "/api/v1/internal/subscriptions/expiring-soon",
                    params={"within_days": within_days},
                    headers=headers,
                )
        except httpx.HTTPError as exc:
            logger.warning("payment_service_client.unreachable", extra={"error": str(exc)})
            return []

        if response.status_code != 200:
            logger.warning(
                "payment_service_client.expiring_soon_failed", extra={"status_code": response.status_code}
            )
            return []

        return response.json().get("data") or []
