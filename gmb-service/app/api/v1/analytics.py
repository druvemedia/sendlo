"""`/gmb/analytics/*` (Task 16): Google performance, reviews, posts and automation for the owner's locations.

Read only, database only, always limited to the signed-in user's enabled locations. `location_id` narrows to one of
them; an unknown, foreign or not enabled id is a 404. Contract: docs/frontend-integration/16-business-analytics.md.
"""

import uuid
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user_id
from app.core.config import get_settings
from app.core.redis import redis_client
from app.db.session import get_db
from app.services.analytics.service import BusinessAnalyticsService, RangeParams
from sendlo_shared.comparison import AnalyticsPeriod, CompareWith
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import success_response

_rate_limit = build_rate_limit_dependency(
    redis_client, limit=get_settings().gmb_analytics_rate_limit_per_minute, window_seconds=60, scope="gmb-analytics")

router = APIRouter(prefix="/gmb/analytics", dependencies=[Depends(_rate_limit)])


def range_params(
    period: AnalyticsPeriod = Query(default="last_30_days"),
    date_from: date | None = Query(default=None, description="With period=custom."),
    date_to: date | None = Query(default=None, description="With period=custom. At most 366 days."),
    compare: CompareWith = Query(default="previous"),
) -> RangeParams:
    return RangeParams(period=period, date_from=date_from, date_to=date_to, compare=compare)


def get_analytics_service(db: AsyncSession = Depends(get_db)) -> BusinessAnalyticsService:
    return BusinessAnalyticsService(session=db, settings=get_settings())


def _json(value: Any) -> Any:
    """Blocks are serialised by their API names (`from`, `to`)."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", by_alias=True)
    if isinstance(value, dict):
        return {key: _json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json(item) for item in value]
    return value


@router.get("/locations")
async def analytics_locations(
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: BusinessAnalyticsService = Depends(get_analytics_service),
) -> dict:
    return success_response(data=_json(await service.locations(user_id=user_id)))


@router.get("/performance")
async def analytics_performance(
    location_id: uuid.UUID | None = None,
    params: RangeParams = Depends(range_params),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: BusinessAnalyticsService = Depends(get_analytics_service),
) -> dict:
    return success_response(data=_json(await service.performance(user_id=user_id, location_id=location_id, params=params)))


@router.get("/keywords")
async def analytics_keywords(
    location_id: uuid.UUID | None = None,
    month: str | None = Query(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$", description="YYYY-MM; default: latest."),
    limit: int = Query(default=20, ge=1, le=100),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: BusinessAnalyticsService = Depends(get_analytics_service),
) -> dict:
    try:
        first = date.fromisoformat(f"{month}-01") if month else None
    except ValueError as exc:  # year 0000
        raise ValidationException("month must be a valid month (YYYY-MM)") from exc
    return success_response(data=_json(
        await service.keywords(user_id=user_id, location_id=location_id, month=first, limit=limit)))


@router.get("/reviews")
async def analytics_reviews(
    location_id: uuid.UUID | None = None,
    params: RangeParams = Depends(range_params),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: BusinessAnalyticsService = Depends(get_analytics_service),
) -> dict:
    return success_response(data=_json(await service.reviews(user_id=user_id, location_id=location_id, params=params)))


@router.get("/posts")
async def analytics_posts(
    location_id: uuid.UUID | None = None,
    params: RangeParams = Depends(range_params),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: BusinessAnalyticsService = Depends(get_analytics_service),
) -> dict:
    return success_response(data=_json(await service.posts(user_id=user_id, location_id=location_id, params=params)))


@router.get("/automation")
async def analytics_automation(
    location_id: uuid.UUID | None = None,
    params: RangeParams = Depends(range_params),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: BusinessAnalyticsService = Depends(get_analytics_service),
) -> dict:
    return success_response(data=_json(await service.automation(user_id=user_id, location_id=location_id, params=params)))


@router.get("/compare-locations")
async def analytics_compare_locations(
    params: RangeParams = Depends(range_params),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: BusinessAnalyticsService = Depends(get_analytics_service),
) -> dict:
    return success_response(data=_json(await service.compare_locations(user_id=user_id, params=params)))


@router.get("/insights")
async def analytics_insights(
    location_id: uuid.UUID | None = None,
    params: RangeParams = Depends(range_params),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: BusinessAnalyticsService = Depends(get_analytics_service),
) -> dict:
    return success_response(data=_json(await service.insights(user_id=user_id, location_id=location_id, params=params)))
