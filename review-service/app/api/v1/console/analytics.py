"""`/api/v1/review/analytics/*` — RC-6 owner analytics (creator JWT).

Read-only. Every route is scoped to a business the caller owns
(`AnalyticsService` calls `BusinessRepository.get_owned`); a `campaign_id`
/ `location_id` that isn't under that business is a 404. No customer
content or PII is ever returned — only counts, categories, booleans and
UTC dates.

No RabbitMQ, no `analytics-service`, no worker: numbers are computed live
from review-service's own operational tables.
"""

import uuid
from datetime import date as date_type

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_analytics_service, get_current_user_id
from app.core.config import get_settings
from app.schemas.analytics import (
    CampaignsResponse,
    FunnelResponse,
    OverviewResponse,
    RatingsResponse,
    ServicesResponse,
    TimeseriesResponse,
)
from app.services.analytics_service import TIMESERIES_METRICS, AnalyticsService
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.period import DateRange, InvalidPeriodError, resolve_period
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/review")

_BASE = "/analytics"


def _date_range(
    period: str = Query("last_7_days"),
    date_from: date_type | None = Query(None),
    date_to: date_type | None = Query(None),
) -> DateRange:
    try:
        dr = resolve_period(period=period, date_from=date_from, date_to=date_to)
    except InvalidPeriodError as exc:
        raise ValidationException(str(exc)) from exc
    cap = get_settings().review_analytics_max_range_days
    if dr.days > cap:
        raise ValidationException(f"Date range must be {cap} days or fewer")
    return dr


@router.get(_BASE + "/overview")
async def overview(
    business_id: uuid.UUID,
    campaign_id: uuid.UUID | None = Query(None),
    location_id: uuid.UUID | None = Query(None),
    user_id: uuid.UUID = Depends(get_current_user_id),
    date_range: DateRange = Depends(_date_range),
    service: AnalyticsService = Depends(get_analytics_service),
) -> dict:
    data = await service.overview(
        user_id=user_id,
        business_id=business_id,
        campaign_id=campaign_id,
        location_id=location_id,
        date_range=date_range,
    )
    return success_response(data=OverviewResponse.model_validate(data).model_dump(mode="json"))


@router.get(_BASE + "/funnel")
async def funnel(
    business_id: uuid.UUID,
    campaign_id: uuid.UUID | None = Query(None),
    location_id: uuid.UUID | None = Query(None),
    user_id: uuid.UUID = Depends(get_current_user_id),
    date_range: DateRange = Depends(_date_range),
    service: AnalyticsService = Depends(get_analytics_service),
) -> dict:
    data = await service.funnel(
        user_id=user_id,
        business_id=business_id,
        campaign_id=campaign_id,
        location_id=location_id,
        date_range=date_range,
    )
    return success_response(data=FunnelResponse.model_validate(data).model_dump(mode="json"))


@router.get(_BASE + "/campaigns")
async def campaigns(
    business_id: uuid.UUID,
    location_id: uuid.UUID | None = Query(None),
    user_id: uuid.UUID = Depends(get_current_user_id),
    date_range: DateRange = Depends(_date_range),
    service: AnalyticsService = Depends(get_analytics_service),
) -> dict:
    data = await service.campaigns(
        user_id=user_id, business_id=business_id, location_id=location_id, date_range=date_range
    )
    return success_response(data=CampaignsResponse.model_validate(data).model_dump(mode="json"))


@router.get(_BASE + "/timeseries")
async def timeseries(
    business_id: uuid.UUID,
    metric: str = Query(...),
    campaign_id: uuid.UUID | None = Query(None),
    location_id: uuid.UUID | None = Query(None),
    user_id: uuid.UUID = Depends(get_current_user_id),
    date_range: DateRange = Depends(_date_range),
    service: AnalyticsService = Depends(get_analytics_service),
) -> dict:
    if metric not in TIMESERIES_METRICS:
        raise ValidationException(
            f"metric must be one of: {', '.join(sorted(TIMESERIES_METRICS))}"
        )
    data = await service.timeseries(
        user_id=user_id,
        business_id=business_id,
        campaign_id=campaign_id,
        location_id=location_id,
        metric=metric,
        date_range=date_range,
    )
    return success_response(data=TimeseriesResponse.model_validate(data).model_dump(mode="json"))


@router.get(_BASE + "/ratings")
async def ratings(
    business_id: uuid.UUID,
    campaign_id: uuid.UUID | None = Query(None),
    location_id: uuid.UUID | None = Query(None),
    user_id: uuid.UUID = Depends(get_current_user_id),
    date_range: DateRange = Depends(_date_range),
    service: AnalyticsService = Depends(get_analytics_service),
) -> dict:
    data = await service.ratings(
        user_id=user_id,
        business_id=business_id,
        campaign_id=campaign_id,
        location_id=location_id,
        date_range=date_range,
    )
    return success_response(data=RatingsResponse.model_validate(data).model_dump(mode="json"))


@router.get(_BASE + "/services")
async def services(
    business_id: uuid.UUID,
    campaign_id: uuid.UUID | None = Query(None),
    location_id: uuid.UUID | None = Query(None),
    user_id: uuid.UUID = Depends(get_current_user_id),
    date_range: DateRange = Depends(_date_range),
    service: AnalyticsService = Depends(get_analytics_service),
) -> dict:
    data = await service.services(
        user_id=user_id,
        business_id=business_id,
        campaign_id=campaign_id,
        location_id=location_id,
        date_range=date_range,
    )
    return success_response(data=ServicesResponse.model_validate(data).model_dump(mode="json"))
