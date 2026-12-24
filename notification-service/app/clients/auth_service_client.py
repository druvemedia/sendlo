"""Thin peer-service HTTP client for auth-service's `GET /internal/users/
{id}/contact-info` (Notification Platform project, Gate 2) — the one piece
of recipient data this service needs but doesn't own (email/phone), and
the one place notification-service calls another service directly rather
than through admin-service (every other internal-to-internal call in this
codebase is brokered by admin-service; this is a plain data lookup with no
acting-admin concept, gated by `build_service_auth_dependency`, not
`build_admin_service_auth_dependency` — see that dependency's docstring
for why the distinction matters).

M-A Phase 1 adds `is_session_active` (`POST /internal/sessions/status`),
which is the opposite of "deliberately minimal": it must never guess, so
anything but a well-formed 200 raises `SessionStatusUnavailable` and the
caller fails closed.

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

# M-A Phase 1: a device registration waits for this, twice at most. Short, because a slow auth-service should
# answer the phone with a quick 503 (it retries at the next launch or foreground), not hold the request.
SESSION_STATUS_TIMEOUT_SECONDS = 3.0


class SessionStatusUnavailable(Exception):
    """auth-service could not say whether the session is active (unreachable, timed out, non-200 or a
    malformed answer). Callers fail closed."""


class AuthServiceClient:
    def __init__(self, *, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._base_url = settings.auth_service_url.rstrip("/")
        self._credential = settings.admin_service_credential
        self._timeout = settings.service_call_timeout_seconds
        # Tests only: an `httpx.MockTransport` in place of the network.
        self._transport = transport

    async def is_session_active(self, *, session_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        """M-A Phase 1: True only when auth-service answers 200 with `{"data": {"active": true}}` for this
        session of this user. `False` for an ended, expired, unknown or foreign session. Anything else
        raises `SessionStatusUnavailable`. Logs carry the status code or error type only, never ids."""
        headers = {"Authorization": f"Bearer {self._credential}"}
        request_id = get_current_request_id()
        if request_id:
            headers[REQUEST_ID_HEADER] = request_id
        body = {"session_id": str(session_id), "user_id": str(user_id)}
        try:
            async with httpx.AsyncClient(
                base_url=self._base_url, timeout=SESSION_STATUS_TIMEOUT_SECONDS, transport=self._transport
            ) as client:
                response = await client.post("/api/v1/internal/sessions/status", json=body, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("auth_service_client.session_status_unreachable", extra={"error_type": type(exc).__name__})
            raise SessionStatusUnavailable("auth-service unreachable") from exc

        if response.status_code != 200:
            logger.warning(
                "auth_service_client.session_status_failed", extra={"status_code": response.status_code}
            )
            raise SessionStatusUnavailable(f"auth-service answered {response.status_code}")
        try:
            active = response.json()["data"]["active"]
        except (ValueError, KeyError, TypeError) as exc:
            logger.warning("auth_service_client.session_status_malformed")
            raise SessionStatusUnavailable("malformed answer") from exc
        if not isinstance(active, bool):
            logger.warning("auth_service_client.session_status_malformed")
            raise SessionStatusUnavailable("malformed answer")
        return active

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
