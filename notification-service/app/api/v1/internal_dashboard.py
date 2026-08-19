"""`/api/v1/internal/dashboard` — Gate 8 admin dashboard/analytics/health.
Consumed exclusively by admin-service, which proxies these thin (same
"owning service aggregates, admin-service only adds RBAC" convention as
every other admin-service dashboard route, e.g. `dashboard.py`'s messaging/
revenue/growth proxies)."""

from datetime import datetime

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_admin_service_caller, get_dashboard_service
from app.schemas.admin_dashboard import (
    NotificationChannelStatsResponse,
    NotificationDashboardOverviewResponse,
    NotificationHealthResponse,
)
from app.services.dashboard_service import DashboardService
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()


@router.get("/dashboard/overview")
async def get_overview(
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: DashboardService = Depends(get_dashboard_service),
) -> dict:
    overview: NotificationDashboardOverviewResponse = await service.get_overview()
    return success_response(data=overview.model_dump(mode="json"))


@router.get("/dashboard/channels")
async def get_channel_stats(
    date_from: datetime | None = Query(default=None),
    date_to: datetime | None = Query(default=None),
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: DashboardService = Depends(get_dashboard_service),
) -> dict:
    stats: NotificationChannelStatsResponse = await service.get_channel_stats(date_from=date_from, date_to=date_to)
    return success_response(data=stats.model_dump(mode="json"))


@router.get("/dashboard/health")
async def get_health(
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: DashboardService = Depends(get_dashboard_service),
) -> dict:
    health: NotificationHealthResponse = await service.get_health()
    return success_response(data=health.model_dump(mode="json"))
