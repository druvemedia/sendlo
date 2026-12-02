"""admin-service's client for gmb-service's admin-scoped endpoints — the
`gmb-service` step of BOTH account-deletion paths (the self-service worker
and, since H1 2026-11-24, the manual admin hard delete; see
`app/services/deletion_plan.py`).

Under product decision D6 (2026-11-06) the step removes ACCESS and retains
history: Google grants are revoked (a revocation Google doesn't confirm fails
the step), local credentials destroyed, the Google identity detached, future
automation and open fixes stopped. GMB rows and stored objects are retained.
See gmb-service `app/services/admin_purge_service.py`."""

from typing import Any

from app.clients.service_client import ServiceClient
from app.core.config import Settings

# Google revocation + many object deletions can outlive the default timeout.
_PURGE_TIMEOUT_SECONDS = 120.0


class GmbServiceClient:
    def __init__(self, settings: Settings) -> None:
        self._client = ServiceClient(base_url=settings.gmb_service_url, settings=settings)

    async def purge_user(self, *, admin_user_id: str, action_id: str, user_id: str) -> dict[str, Any]:
        return await self._client.request(
            "DELETE", f"/api/v1/internal/users/{user_id}/purge",
            admin_user_id=admin_user_id, action_id=action_id, timeout=_PURGE_TIMEOUT_SECONDS,
        )

    # ------------------------------------------------------------------ GMB-AUTOFIX M2.5: manual resolution
    # gmb-service `app/api/v1/internal_fix_resolutions.py`. The acting administrator travels ONLY as the
    # authenticated `X-Admin-User-ID` header (never in the body); gmb-service enforces W5 eligibility, the
    # two-person rule and write-once storage. None of these calls reaches Google.
    async def list_fix_resolutions(self, *, admin_user_id: str, action_id: str, state: str, page: int,
                                   page_size: int) -> dict[str, Any]:
        return await self._client.request(
            "GET", "/api/v1/internal/gmb/fix-resolutions", admin_user_id=admin_user_id, action_id=action_id,
            params={"state": state, "page": page, "page_size": page_size}, conflict_errors=True,
        )

    async def get_fix_resolution(self, *, admin_user_id: str, action_id: str, fix_id: str) -> dict[str, Any]:
        return await self._client.request(
            "GET", f"/api/v1/internal/gmb/fixes/{fix_id}/resolution", admin_user_id=admin_user_id,
            action_id=action_id, conflict_errors=True,
        )

    async def act_on_fix_resolution(self, *, admin_user_id: str, action_id: str, fix_id: str,
                                    body: dict[str, Any]) -> dict[str, Any]:
        return await self._client.request(
            "POST", f"/api/v1/internal/gmb/fixes/{fix_id}/resolution", admin_user_id=admin_user_id,
            action_id=action_id, json=body, conflict_errors=True,
        )
