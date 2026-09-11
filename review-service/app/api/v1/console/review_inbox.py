"""`/api/v1/review/reviews` + `/api/v1/review/feedback` — GAP-3 owner
reviews / private-feedback inbox (creator JWT, read-only).

Two endpoints, not one: `ReviewCollection` (GOOGLE branch) and
`PrivateFeedback` (PRIVATE branch) are genuinely different authoritative
tables with different content — see `app/schemas/review_inbox.py`'s module
docstring. `business_id` is a required query parameter and
`campaign_id`/`location_id` are optional narrowing filters, the same shape
RC-6 analytics already uses (`app/api/v1/console/analytics.py`) rather than
nesting under `/businesses/{business_id}/...` — this is a cross-cutting,
filterable *report* over a business's activity, not a resource keyed
one-to-one by its path.

Google/private branch selection is the choice of endpoint, not a query
parameter — there is no unified "activity" row in the database to filter
a branch out of.
"""

import uuid
from datetime import date as date_type

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_current_user_id, get_review_inbox_service
from app.core.config import get_settings
from app.services.review_inbox_service import ReviewInboxService
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter(prefix="/review")
settings = get_settings()


@router.get("/reviews")
async def list_reviews(
    business_id: uuid.UUID,
    campaign_id: uuid.UUID | None = Query(None),
    location_id: uuid.UUID | None = Query(None),
    rating: int | None = Query(None, ge=4, le=5, description="GOOGLE branch ratings are 4-5 only"),
    date_from: date_type | None = Query(None),
    date_to: date_type | None = Query(None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(
        default=settings.review_inbox_default_page_size, ge=1, le=settings.review_inbox_max_page_size
    ),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: ReviewInboxService = Depends(get_review_inbox_service),
) -> dict:
    items, total = await service.list_reviews(
        user_id=user_id,
        business_id=business_id,
        campaign_id=campaign_id,
        location_id=location_id,
        rating=rating,
        date_from=date_from,
        date_to=date_to,
        page=page,
        page_size=page_size,
    )
    data = [i.model_dump(mode="json") for i in items]
    return success_response(
        data=data, metadata=ResponseMetadata(page=page, page_size=page_size, total=total)
    )


@router.get("/feedback")
async def list_feedback(
    business_id: uuid.UUID,
    campaign_id: uuid.UUID | None = Query(None),
    location_id: uuid.UUID | None = Query(None),
    rating: int | None = Query(None, ge=1, le=3, description="PRIVATE branch ratings are 1-3 only"),
    date_from: date_type | None = Query(None),
    date_to: date_type | None = Query(None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(
        default=settings.review_inbox_default_page_size, ge=1, le=settings.review_inbox_max_page_size
    ),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: ReviewInboxService = Depends(get_review_inbox_service),
) -> dict:
    items, total = await service.list_feedback(
        user_id=user_id,
        business_id=business_id,
        campaign_id=campaign_id,
        location_id=location_id,
        rating=rating,
        date_from=date_from,
        date_to=date_to,
        page=page,
        page_size=page_size,
    )
    data = [i.model_dump(mode="json") for i in items]
    return success_response(
        data=data, metadata=ResponseMetadata(page=page, page_size=page_size, total=total)
    )
