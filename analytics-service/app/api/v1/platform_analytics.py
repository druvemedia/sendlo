"""Platform-wide analytics — `GET /api/v1/platform-analytics/*`.

Deliberately has NO admin/role authorization dependency anywhere in this
file. Analytics Platform, Phase 1 review (final, approved): "Analytics
should NOT own admin authorization... the Admin Panel will own
administrator authentication, roles, and permissions. Analytics-service
must not introduce its own admin role system or temporary admin allowlist."

The only access control today is that these routes are not registered in
`infra/nginx/conf.d/sendlo.conf`'s public ingress — see that file's
`/platform-analytics` comment — so they're reachable exclusively from
inside the `sendlo-network` Docker network, the same trust boundary every
other internal service-to-service call in this repo already relies on
(Postgres/Redis/RabbitMQ are never exposed publicly either). When the
Admin Panel is built, its backend consumes these endpoints over that same
internal network, after doing its own admin authentication/authorization
first — this service still does not need to know what an "admin" is.
"""

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_metrics_repo
from app.repositories.daily_metrics_repository import DailyMetricsRepository
from app.services import platform_analytics_service
from app.services.metric_definitions import METRIC_DEFINITIONS
from sendlo_shared.period import DateRange
from sendlo_shared.responses import success_response

from app.api.v1.analytics import get_date_range

router = APIRouter(prefix="/platform-analytics")


@router.get("/overview")
async def get_overview(
    date_range: DateRange = Depends(get_date_range), repo: DailyMetricsRepository = Depends(get_metrics_repo)
):
    data = await platform_analytics_service.get_overview(date_range=date_range, repo=repo)
    return success_response(data=data)


@router.get("/users")
async def get_users(
    date_range: DateRange = Depends(get_date_range), repo: DailyMetricsRepository = Depends(get_metrics_repo)
):
    data = await platform_analytics_service.get_users(date_range=date_range, repo=repo)
    return success_response(data=data)


@router.get("/revenue")
async def get_revenue(
    date_range: DateRange = Depends(get_date_range), repo: DailyMetricsRepository = Depends(get_metrics_repo)
):
    data = await platform_analytics_service.get_revenue(date_range=date_range, repo=repo)
    return success_response(data=data)


@router.get("/messaging")
async def get_messaging(
    date_range: DateRange = Depends(get_date_range), repo: DailyMetricsRepository = Depends(get_metrics_repo)
):
    data = await platform_analytics_service.get_messaging(date_range=date_range, repo=repo)
    return success_response(data=data)


@router.get("/channels")
async def get_channels(
    date_range: DateRange = Depends(get_date_range), repo: DailyMetricsRepository = Depends(get_metrics_repo)
):
    data = await platform_analytics_service.get_channels(date_range=date_range, repo=repo)
    return success_response(data=data)


@router.get("/growth")
async def get_growth(
    date_range: DateRange = Depends(get_date_range), repo: DailyMetricsRepository = Depends(get_metrics_repo)
):
    data = await platform_analytics_service.get_growth(date_range=date_range, repo=repo)
    return success_response(data=data)


@router.get("/metric-definitions")
async def get_metric_definitions():
    return success_response(data=METRIC_DEFINITIONS)
