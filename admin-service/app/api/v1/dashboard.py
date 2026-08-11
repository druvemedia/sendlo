"""`/api/v1/admin/dashboard/*` — thin passthrough to analytics-service's
`/platform-analytics/*`. admin-service never recomputes or duplicates these
calculations (Admin Panel Phase 0 audit, Section O) — it only adds RBAC in
front of them, since analytics-service itself deliberately has none.
"""

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_analytics_service_client, require_permission
from app.clients.analytics_service_client import AnalyticsServiceClient
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/dashboard")

_PERMISSION = "dashboard.read"


def _period_params(
    period: str = Query(default="last_7_days"),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
) -> dict:
    params = {"period": period}
    if date_from:
        params["date_from"] = date_from
    if date_to:
        params["date_to"] = date_to
    return params


@router.get("/overview")
async def overview(
    params: dict = Depends(_period_params),
    _admin_id=Depends(require_permission(_PERMISSION)),
    client: AnalyticsServiceClient = Depends(get_analytics_service_client),
) -> dict:
    data = await client.get("/api/v1/platform-analytics/overview", params=params)
    return success_response(data=data.get("data"))


@router.get("/users")
async def users(
    params: dict = Depends(_period_params),
    _admin_id=Depends(require_permission(_PERMISSION)),
    client: AnalyticsServiceClient = Depends(get_analytics_service_client),
) -> dict:
    data = await client.get("/api/v1/platform-analytics/users", params=params)
    return success_response(data=data.get("data"))


@router.get("/revenue")
async def revenue(
    params: dict = Depends(_period_params),
    _admin_id=Depends(require_permission(_PERMISSION)),
    client: AnalyticsServiceClient = Depends(get_analytics_service_client),
) -> dict:
    data = await client.get("/api/v1/platform-analytics/revenue", params=params)
    return success_response(data=data.get("data"))


@router.get("/messaging")
async def messaging(
    params: dict = Depends(_period_params),
    _admin_id=Depends(require_permission(_PERMISSION)),
    client: AnalyticsServiceClient = Depends(get_analytics_service_client),
) -> dict:
    data = await client.get("/api/v1/platform-analytics/messaging", params=params)
    return success_response(data=data.get("data"))


@router.get("/channels")
async def channels(
    params: dict = Depends(_period_params),
    _admin_id=Depends(require_permission(_PERMISSION)),
    client: AnalyticsServiceClient = Depends(get_analytics_service_client),
) -> dict:
    data = await client.get("/api/v1/platform-analytics/channels", params=params)
    return success_response(data=data.get("data"))


@router.get("/growth")
async def growth(
    params: dict = Depends(_period_params),
    _admin_id=Depends(require_permission(_PERMISSION)),
    client: AnalyticsServiceClient = Depends(get_analytics_service_client),
) -> dict:
    data = await client.get("/api/v1/platform-analytics/growth", params=params)
    return success_response(data=data.get("data"))
