"""Thin peer-service HTTP client for instagram-service's `GET /internal/
instagram-accounts/token-expiring-soon` (Notification Platform project,
Gate 6) — the "Instagram token expiring soon" scheduled check's source
data. Same plain peer-read shape as `AuthServiceClient`/
`PaymentServiceClient`/`UsageServiceClient`.
"""

import httpx

from app.core.config import Settings
from sendlo_shared.constants import REQUEST_ID_HEADER
from sendlo_shared.logging import get_current_request_id, get_logger

logger = get_logger("notification-service.instagram_service_client")


class InstagramServiceClient:
    def __init__(self, *, settings: Settings) -> None:
        self._base_url = settings.instagram_service_url.rstrip("/")
        self._credential = settings.admin_service_credential
        self._timeout = settings.service_call_timeout_seconds

    async def list_accounts_token_expiring_soon(self, *, within_days: int) -> list[dict]:
        """Returns `[]` on any failure — never raises. Each item is
        instagram-service's own `InternalInstagramAccountResponse` shape:
        `id`, `user_id`, `username`, `token_expires_at`, etc. — never
        `access_token`."""
        headers = {"Authorization": f"Bearer {self._credential}"}
        request_id = get_current_request_id()
        if request_id:
            headers[REQUEST_ID_HEADER] = request_id
        try:
            async with httpx.AsyncClient(base_url=self._base_url, timeout=self._timeout) as client:
                response = await client.get(
                    "/api/v1/internal/instagram-accounts/token-expiring-soon",
                    params={"within_days": within_days},
                    headers=headers,
                )
        except httpx.HTTPError as exc:
            logger.warning("instagram_service_client.unreachable", extra={"error": str(exc)})
            return []

        if response.status_code != 200:
            logger.warning(
                "instagram_service_client.token_expiring_soon_failed",
                extra={"status_code": response.status_code},
            )
            return []

        return response.json().get("data") or []
