"""Thin peer-service HTTP client for auth-service's `GET /internal/users/
{id}/contact-info` (Notification Platform project, Gate 2) — the one piece
of recipient data this service needs but doesn't own (email/phone), and
the one place notification-service calls another service directly rather
than through admin-service (every other internal-to-internal call in this
codebase is brokered by admin-service; this is a plain data lookup with no
acting-admin concept, gated by `build_service_auth_dependency`, not
`build_admin_service_auth_dependency` — see that dependency's docstring
for why the distinction matters).

Deliberately minimal: no exception-type mapping beyond "resolved" vs "not
resolved" — a dispatch failure to reach auth-service, or a 404 (user
genuinely gone), both just mean "can't send this delivery right now,"
handled identically by the dispatch worker's own retry/failure logic.
"""

import uuid

import httpx

from app.core.config import Settings
from sendlo_shared.constants import REQUEST_ID_HEADER
from sendlo_shared.logging import get_current_request_id, get_logger

logger = get_logger("notification-service.auth_service_client")


class AuthServiceClient:
    def __init__(self, *, settings: Settings) -> None:
        self._base_url = settings.auth_service_url.rstrip("/")
        self._credential = settings.admin_service_credential
        self._timeout = settings.service_call_timeout_seconds

    async def get_contact_info(self, user_id: uuid.UUID) -> dict | None:
        """Returns `{"email": str, "phone": str | None}`, or `None` if the
        user doesn't exist or the call otherwise fails (network error,
        non-2xx) — callers treat both as "can't resolve this recipient
        right now," never crash the caller."""
        headers = {"Authorization": f"Bearer {self._credential}"}
        request_id = get_current_request_id()
        if request_id:
            headers[REQUEST_ID_HEADER] = request_id
        try:
            async with httpx.AsyncClient(base_url=self._base_url, timeout=self._timeout) as client:
                response = await client.get(f"/api/v1/internal/users/{user_id}/contact-info", headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("auth_service_client.unreachable", extra={"user_id": str(user_id), "error": str(exc)})
            return None

        if response.status_code != 200:
            logger.warning(
                "auth_service_client.contact_info_failed",
                extra={"user_id": str(user_id), "status_code": response.status_code},
            )
            return None

        return response.json().get("data")
