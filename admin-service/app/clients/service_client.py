"""HTTP client admin-service uses to call the admin-scoped endpoints an
owning service (payment-service, auth-service) exposes.

Every request is authenticated with the shared `ADMIN_SERVICE_CREDENTIAL`
plus identity/audit headers — see
`sendlo_shared.security.service_credential` for what the target service
does with them. This is the ONLY way admin-service reads or writes another
service's business data; it never queries another service's database
directly (Admin Panel Phase 0 audit's core rule).
"""

from typing import Any

import httpx

from app.core.config import Settings
from sendlo_shared.constants import REQUEST_ID_HEADER
from sendlo_shared.exceptions import (
    ConflictException,
    ExternalServiceException,
    NotFoundException,
    RateLimitException,
    UnauthorizedException,
    ValidationException,
)
from sendlo_shared.logging import get_current_request_id


class ServiceClient:
    """Thin authenticated HTTP client for one downstream service."""

    def __init__(self, *, base_url: str, settings: Settings) -> None:
        self._base_url = base_url.rstrip("/")
        self._settings = settings

    def _headers(self, *, admin_user_id: str, action_id: str | None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._settings.admin_service_credential}",
            "X-Admin-Service-Identity": "admin-service",
            "X-Admin-User-ID": admin_user_id,
        }
        if action_id:
            headers["X-Admin-Action-ID"] = action_id
        request_id = get_current_request_id()
        if request_id:
            headers[REQUEST_ID_HEADER] = request_id
        return headers

    async def request(
        self,
        method: str,
        path: str,
        *,
        admin_user_id: str,
        action_id: str | None = None,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        timeout: float | None = None,
        conflict_errors: bool = False,
    ) -> dict[str, Any]:
        """`timeout` overrides `settings.service_call_timeout_seconds` for a
        single call — needed by the one downstream route (review-service's
        questionnaire-draft generation) that legitimately runs far longer
        than every other proxied call. Every existing caller omits it and
        gets the exact same shared default as before."""
        headers = self._headers(admin_user_id=admin_user_id, action_id=action_id)
        try:
            async with httpx.AsyncClient(
                base_url=self._base_url,
                timeout=timeout if timeout is not None else self._settings.service_call_timeout_seconds,
            ) as client:
                response = await client.request(method, path, headers=headers, params=params, json=json)
        except httpx.HTTPError as exc:
            raise ExternalServiceException(f"Failed to reach {self._base_url}: {exc}") from exc

        if response.status_code == 404:
            raise NotFoundException("Resource not found upstream")
        if response.status_code in (401, 403):
            raise UnauthorizedException("admin-service was rejected by the downstream service")
        if response.status_code == 409:
            # Admin Control Plane project: previously fell through to the
            # generic >=400 branch below and surfaced as a 502
            # (ExternalServiceException) — losing the real "invalid
            # lifecycle transition" / "referenced, cannot delete" semantic
            # a downstream `ConflictException` carries. The user lifecycle
            # (suspend/restore/delete state machine) and plan-delete
            # reference-protection both depend on this distinction reaching
            # the admin API caller as a real 409, not a generic failure.
            # GMB-AUTOFIX M2.5: opt-in (default off, so every existing caller is unchanged) — the downstream's
            # machine-readable conflict codes (e.g. SAME_ADMINISTRATOR) are passed on to the admin caller.
            raise ConflictException(_safe_message(response) or "Downstream service reported a conflict",
                                    errors=_safe_errors(response) if conflict_errors else None)
        if response.status_code == 422:
            raise ValidationException("Downstream service rejected the request", errors=_safe_errors(response))
        if response.status_code == 429:
            raise RateLimitException("Downstream service is rate-limiting this request")
        if response.status_code >= 400:
            raise ExternalServiceException(f"Downstream service returned {response.status_code}")

        return response.json()


def _safe_errors(response: httpx.Response) -> list[dict[str, Any]]:
    try:
        return response.json().get("errors", [])
    except ValueError:
        return []


def _safe_message(response: httpx.Response) -> str | None:
    try:
        return response.json().get("message")
    except ValueError:
        return None
