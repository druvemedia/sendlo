"""`/gmb/locations/{id}/reviews`, `/gmb/reviews/{id}`, and
`/gmb/locations/{id}/sync` routes (Phase 2).
"""

import uuid

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_current_user_id, get_review_query_service, get_unrestricted_user_id
from app.core.redis import redis_client
from app.models.gmb_reply_generation_attempt import GmbReplyGenerationAttempt
from app.schemas.review import GmbReviewReplySummary, GmbReviewResponse
from app.services.review_query_service import ReviewQueryService
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter()


def _reply_summary(attempt: GmbReplyGenerationAttempt | None) -> dict | None:
    if attempt is None:
        return None
    return GmbReviewReplySummary.model_validate(attempt).model_dump(mode="json")


def _review_response(review, attempt: GmbReplyGenerationAttempt | None) -> dict:
    """GMB-9H: same "validate the base object, then inject the second-query
    field" convention `automation_settings.py::_settings_response` already
    established for `automation_consent` — `reply` isn't an ORM attribute
    of `GmbReview`, so it's attached here rather than expecting
    `GmbReviewResponse.model_validate` to find it on the review object."""
    data = GmbReviewResponse.model_validate(review).model_dump(mode="json")
    data["reply"] = _reply_summary(attempt)
    return data

# GMB-3: `request_sync` itself is cheap (a couple of ownership/eligibility reads plus a timestamp+status
# write — see `ReviewQueryService.request_sync`/`GmbLocationRepository.mark_queued`), but with no limit a
# caller could repeatedly mark a location "due now," bypassing the normal
# `GMB_REVIEW_SYNC_INTERVAL_SECONDS` cadence and forcing the worker to hit
# Google far more often than intended for that location (Step 13's "one
# location cannot enter an uncontrolled sync loop"). Same
# limit/window/pattern as `locations.py`'s `enable_location_rate_limit` —
# another cheap, DB-only, ownership-gated write trigger.
manual_sync_rate_limit = build_rate_limit_dependency(
    redis_client, limit=30, window_seconds=60, scope="gmb-reviews-sync"
)


@router.get("/gmb/locations/{location_id}/reviews")
async def list_reviews(
    location_id: uuid.UUID,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user_id: uuid.UUID = Depends(get_current_user_id),
    review_service: ReviewQueryService = Depends(get_review_query_service),
) -> dict:
    offset = (page - 1) * page_size
    reviews, total, current_attempts = await review_service.list_for_location(
        user_id=user_id, location_id=location_id, offset=offset, limit=page_size
    )
    return success_response(
        data=[_review_response(r, current_attempts.get(r.id)) for r in reviews],
        metadata=ResponseMetadata(page=page, page_size=page_size, total=total),
    )


@router.get("/gmb/reviews/{review_id}")
async def get_review(
    review_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    review_service: ReviewQueryService = Depends(get_review_query_service),
) -> dict:
    review, current_attempt = await review_service.get(user_id=user_id, review_id=review_id)
    return success_response(data=_review_response(review, current_attempt))


@router.post("/gmb/locations/{location_id}/sync", dependencies=[Depends(manual_sync_rate_limit)])
async def request_sync(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    review_service: ReviewQueryService = Depends(get_review_query_service),
) -> dict:
    """Marks the location due for the review-sync-worker's next poll pass
    (within `GMB_REVIEW_SYNC_POLL_INTERVAL_SECONDS`) and sets
    `review_sync_status = PENDING` — does NOT call Google inline in this
    request. Raises a 409 (via `ConflictException`) instead of queueing a
    location the worker could never actually pick up — see
    `ReviewQueryService.request_sync`'s own docstring for the exact
    eligibility gate.
    """
    await review_service.request_sync(user_id=user_id, location_id=location_id)
    return success_response(message="Review sync queued")
