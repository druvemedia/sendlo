"""`/gmb/locations/{id}/reviews`, `/gmb/reviews/{id}`, and
`/gmb/locations/{id}/sync` routes (Phase 2).
"""

import uuid

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_current_user_id, get_review_query_service
from app.schemas.review import GmbReviewResponse
from app.services.review_query_service import ReviewQueryService
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter()


@router.get("/gmb/locations/{location_id}/reviews")
async def list_reviews(
    location_id: uuid.UUID,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user_id: uuid.UUID = Depends(get_current_user_id),
    review_service: ReviewQueryService = Depends(get_review_query_service),
) -> dict:
    offset = (page - 1) * page_size
    reviews, total = await review_service.list_for_location(
        user_id=user_id, location_id=location_id, offset=offset, limit=page_size
    )
    return success_response(
        data=[GmbReviewResponse.model_validate(r).model_dump(mode="json") for r in reviews],
        metadata=ResponseMetadata(page=page, page_size=page_size, total=total),
    )


@router.get("/gmb/reviews/{review_id}")
async def get_review(
    review_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    review_service: ReviewQueryService = Depends(get_review_query_service),
) -> dict:
    review = await review_service.get(user_id=user_id, review_id=review_id)
    return success_response(data=GmbReviewResponse.model_validate(review).model_dump(mode="json"))


@router.post("/gmb/locations/{location_id}/sync")
async def request_sync(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    review_service: ReviewQueryService = Depends(get_review_query_service),
) -> dict:
    """Marks the location due for the review-sync-worker's next poll pass
    (within `GMB_REVIEW_SYNC_POLL_INTERVAL_SECONDS`) — does NOT call
    Google inline in this request. See `ReviewQueryService.request_sync`.
    """
    await review_service.request_sync(user_id=user_id, location_id=location_id)
    return success_response(message="Review sync queued")
