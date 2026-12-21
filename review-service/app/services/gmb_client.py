"""Task 16: the one question review-service asks gmb-service: does this Google location belong to this user?

Used only when an owner links a location, never when results are read. No answer is an error, not a yes.
"""

import uuid

import httpx

from app.core.config import Settings
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_logger

logger = get_logger("review-service.gmb_client")


class GmbServiceClient:
    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._settings = settings
        self._transport = transport

    async def owns_location(self, *, user_id: uuid.UUID, gmb_location_id: uuid.UUID) -> bool:
        path = f"/api/v1/internal/gmb/users/{user_id}/locations/{gmb_location_id}"
        try:
            async with httpx.AsyncClient(
                base_url=self._settings.gmb_service_url, timeout=self._settings.gmb_service_timeout_seconds,
                transport=self._transport,
            ) as client:
                response = await client.get(path, headers={
                    "Authorization": f"Bearer {self._settings.admin_service_credential}",
                    "X-Service-Caller": "review-service",
                })
                response.raise_for_status()
                owned = response.json()["data"]["owned"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            logger.warning("gmb_service.ownership_check_failed", extra={"error_type": type(exc).__name__})
            raise ExternalServiceException("The Google location could not be checked. Please try again shortly.") from exc
        return owned is True
