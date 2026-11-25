"""GMB-10G: recurring post series routes — `/gmb/locations/{id}/post-series*`
and `/gmb/post-series/{id}*`.

Structured recurrence only (no cron). Every route resolves ownership through the
existing user -> account -> location chain; request bodies forbid extra fields, so
a `location_id`, `post_id`, Google resource id or provider key in a body is a 422.
Approval of a generated occurrence draft is NOT here: it is the existing
`POST /gmb/posts/{id}/approve`, which schedules the draft through 10F.
"""

import uuid

from fastapi import APIRouter, Depends, Header, Query, Response

from app.api.deps import get_current_user_id, get_post_series_service, get_unrestricted_user_id
from app.core.redis import redis_client
from app.models.enums import GmbPostSeriesOccurrenceStatus
from app.schemas.post_series import (
    GmbPostSeriesCreateRequest,
    GmbPostSeriesOccurrenceResponse,
    GmbPostSeriesResponse,
    GmbPostSeriesUpdateRequest,
)
from app.services.gmb_post_series_service import GmbPostSeriesService
from app.services.series_idempotency import validate_key
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter()

# DB-only writes (no Google call); each family its own scope.
series_create_rate_limit = build_rate_limit_dependency(redis_client, limit=10, window_seconds=60, scope="gmb-post-series-create")
series_update_rate_limit = build_rate_limit_dependency(redis_client, limit=20, window_seconds=60, scope="gmb-post-series-update")
series_state_rate_limit = build_rate_limit_dependency(redis_client, limit=10, window_seconds=60, scope="gmb-post-series-state")
series_skip_rate_limit = build_rate_limit_dependency(redis_client, limit=20, window_seconds=60, scope="gmb-post-series-skip")


def _series(row) -> dict:
    return GmbPostSeriesResponse.from_row(row).model_dump(mode="json")


@router.post("/gmb/locations/{location_id}/post-series", dependencies=[Depends(series_create_rate_limit)])
async def create_series(
    location_id: uuid.UUID,
    body: GmbPostSeriesCreateRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbPostSeriesService = Depends(get_post_series_service),
) -> dict:
    """Optional `Idempotency-Key` (see `app.services.series_idempotency`): with it, a resend of the
    same request returns the ORIGINAL 200 response (same series id; `Idempotent-Replayed: true`) and
    creates nothing; the same key with a different body is a 409 `IDEMPOTENCY_KEY_MISMATCH`.
    Without it the request is processed as before — with no duplicate protection."""
    key = validate_key(idempotency_key)
    if key is None:
        row = await service.create(user_id=user_id, location_id=location_id, data=body.model_dump())
        return success_response(message="Post series created", data=_series(row))
    result = await service.create_idempotent(user_id=user_id, location_id=location_id, data=body.model_dump(), idempotency_key=key)
    response.status_code = result.status
    if result.replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return success_response(message="Post series created", data=result.body)


@router.get("/gmb/locations/{location_id}/post-series")
async def list_series(
    location_id: uuid.UUID,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbPostSeriesService = Depends(get_post_series_service),
) -> dict:
    rows, total = await service.list_for_location(
        user_id=user_id, location_id=location_id, offset=(page - 1) * page_size, limit=page_size
    )
    return success_response(
        data=[_series(r) for r in rows], metadata=ResponseMetadata(page=page, page_size=page_size, total=total)
    )


@router.get("/gmb/post-series/{series_id}")
async def get_series(
    series_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbPostSeriesService = Depends(get_post_series_service),
) -> dict:
    return success_response(data=_series(await service.get(user_id=user_id, series_id=series_id)))


@router.put("/gmb/post-series/{series_id}", dependencies=[Depends(series_update_rate_limit)])
async def update_series(
    series_id: uuid.UUID,
    body: GmbPostSeriesUpdateRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbPostSeriesService = Depends(get_post_series_service),
) -> dict:
    """Partial edit with an optimistic `version`. A pattern change re-derives FUTURE
    occurrences; template changes affect future drafts only."""
    changes = body.model_dump(exclude_unset=True)
    version = changes.pop("version")
    row = await service.update(user_id=user_id, series_id=series_id, version=version, changes=changes)
    return success_response(message="Post series updated", data=_series(row))


@router.post("/gmb/post-series/{series_id}/pause", dependencies=[Depends(series_state_rate_limit)])
async def pause_series(
    series_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbPostSeriesService = Depends(get_post_series_service),
) -> dict:
    return success_response(message="Post series paused", data=_series(await service.pause(user_id=user_id, series_id=series_id)))


@router.post("/gmb/post-series/{series_id}/resume", dependencies=[Depends(series_state_rate_limit)])
async def resume_series(
    series_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbPostSeriesService = Depends(get_post_series_service),
) -> dict:
    return success_response(message="Post series resumed", data=_series(await service.resume(user_id=user_id, series_id=series_id)))


@router.delete("/gmb/post-series/{series_id}", dependencies=[Depends(series_state_rate_limit)])
async def cancel_series(
    series_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbPostSeriesService = Depends(get_post_series_service),
) -> dict:
    return success_response(message="Post series cancelled", data=_series(await service.cancel(user_id=user_id, series_id=series_id)))


@router.get("/gmb/post-series/{series_id}/occurrences")
async def list_occurrences(
    series_id: uuid.UUID,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    status: GmbPostSeriesOccurrenceStatus | None = Query(default=None),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbPostSeriesService = Depends(get_post_series_service),
) -> dict:
    rows, total = await service.list_occurrences(
        user_id=user_id, series_id=series_id, offset=(page - 1) * page_size, limit=page_size,
        status=status.value if status else None,
    )
    return success_response(
        data=[GmbPostSeriesOccurrenceResponse.model_validate(r).model_dump(mode="json") for r in rows],
        metadata=ResponseMetadata(page=page, page_size=page_size, total=total),
    )


@router.post("/gmb/post-series/{series_id}/occurrences/{occurrence_id}/skip", dependencies=[Depends(series_skip_rate_limit)])
async def skip_occurrence(
    series_id: uuid.UUID,
    occurrence_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbPostSeriesService = Depends(get_post_series_service),
) -> dict:
    """Skip one slot without touching the series. The slot's key stays occupied, so
    it is never recreated. `409` once it is publishing / published / ended."""
    row = await service.skip(user_id=user_id, series_id=series_id, occurrence_id=occurrence_id)
    return success_response(
        message="Occurrence skipped", data=GmbPostSeriesOccurrenceResponse.model_validate(row).model_dump(mode="json")
    )
