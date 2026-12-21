"""Creator-facing analytics — `GET /api/v1/analytics/*`. Every route is
JWT-authenticated and scoped to the caller's own `workspace_id` (= their
`user_id`, per the no-Workspace-entity precedent established in an earlier
feature this session); `workspace_id` is never taken from a query param or
request body, only from the verified JWT `sub` claim, so a creator can
never query another creator's data by guessing an id.
"""

from datetime import date as date_type

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_current_user_id, get_metrics_repo
from app.repositories.daily_metrics_repository import DailyMetricsRepository
from app.services import automation_summary_service, creator_analytics_service
from app.services.metric_definitions import METRIC_DEFINITIONS
from sendlo_shared.comparison import AnalyticsPeriod, CompareWith
from sendlo_shared.period import DateRange, InvalidPeriodError, resolve_period
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/analytics")


async def get_date_range(
    period: str = Query("last_7_days"),
    date_from: date_type | None = Query(None),
    date_to: date_type | None = Query(None),
) -> DateRange:
    try:
        return resolve_period(period=period, date_from=date_from, date_to=date_to)
    except InvalidPeriodError as exc:
        raise ValidationException(str(exc)) from exc


@router.get("/overview")
async def get_overview(
    user_id: str = Depends(get_current_user_id),
    date_range: DateRange = Depends(get_date_range),
    repo: DailyMetricsRepository = Depends(get_metrics_repo),
):
    data = await creator_analytics_service.get_overview(workspace_id=user_id, date_range=date_range, repo=repo)
    return success_response(data=data)


@router.get("/messaging")
async def get_messaging(
    channel_account_id: str | None = Query(None),
    user_id: str = Depends(get_current_user_id),
    date_range: DateRange = Depends(get_date_range),
    repo: DailyMetricsRepository = Depends(get_metrics_repo),
):
    data = await creator_analytics_service.get_messaging(
        workspace_id=user_id, date_range=date_range, repo=repo, channel_account_id=channel_account_id
    )
    return success_response(data=data)


@router.get("/engagement")
async def get_engagement(
    user_id: str = Depends(get_current_user_id),
    date_range: DateRange = Depends(get_date_range),
    repo: DailyMetricsRepository = Depends(get_metrics_repo),
):
    data = await creator_analytics_service.get_engagement(workspace_id=user_id, date_range=date_range, repo=repo)
    return success_response(data=data)


@router.get("/automation")
async def get_automation(
    user_id: str = Depends(get_current_user_id),
    date_range: DateRange = Depends(get_date_range),
    repo: DailyMetricsRepository = Depends(get_metrics_repo),
):
    data = await creator_analytics_service.get_automation(workspace_id=user_id, date_range=date_range, repo=repo)
    return success_response(data=data)


@router.get("/followers")
async def get_followers(
    user_id: str = Depends(get_current_user_id),
    date_range: DateRange = Depends(get_date_range),
    repo: DailyMetricsRepository = Depends(get_metrics_repo),
):
    data = await creator_analytics_service.get_followers(workspace_id=user_id, date_range=date_range, repo=repo)
    return success_response(data=data)


@router.get("/content")
async def get_content(
    user_id: str = Depends(get_current_user_id),
    date_range: DateRange = Depends(get_date_range),
    repo: DailyMetricsRepository = Depends(get_metrics_repo),
):
    data = await creator_analytics_service.get_content(workspace_id=user_id, date_range=date_range, repo=repo)
    return success_response(data=data)


@router.get("/conversions")
async def get_conversions(
    user_id: str = Depends(get_current_user_id),
    date_range: DateRange = Depends(get_date_range),
    repo: DailyMetricsRepository = Depends(get_metrics_repo),
):
    data = await creator_analytics_service.get_conversions(workspace_id=user_id, date_range=date_range, repo=repo)
    return success_response(data=data)


@router.get("/automation-summary")
async def get_automation_summary(
    period: AnalyticsPeriod = Query("last_30_days"),
    date_from: date_type | None = Query(None),
    date_to: date_type | None = Query(None),
    compare: CompareWith = Query("previous", description="`previous` period or the same dates last `year`."),
    user_id: str = Depends(get_current_user_id),
    repo: DailyMetricsRepository = Depends(get_metrics_repo),
):
    """Task 16: Instagram automation with a fair comparison. UTC days, up to the last finished day."""
    data = await automation_summary_service.get_automation_summary(
        workspace_id=user_id, period=period, date_from=date_from, date_to=date_to, compare=compare, repo=repo
    )
    data["metrics"] = {name: block.model_dump(mode="json", by_alias=True) for name, block in data["metrics"].items()}
    return success_response(data=data)


@router.get("/metric-definitions")
async def get_metric_definitions(user_id: str = Depends(get_current_user_id)):
    return success_response(data=METRIC_DEFINITIONS)
