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
