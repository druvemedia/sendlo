"""`/gmb/locations/{id}/context` routes — admin-managed, manual-only business
context (Phase 1 constraint, see `GmbBusinessContext`'s model docstring).
"""

import uuid

from fastapi import APIRouter, Depends, File, Response, UploadFile

from app.api.deps import get_business_context_service, get_current_user_id, get_logo_service, get_unrestricted_user_id
from app.core.config import get_settings
from app.core.redis import redis_client
from app.schemas.business_context import BusinessContextResponse, BusinessContextUpsertRequest
from app.services.business_context_service import BusinessContextService
from app.services.gmb_logo_service import GmbLogoService
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import success_response

router = APIRouter()
settings = get_settings()

# GMB-10D.2: per-user cap on logo writes (image decode is the expensive part),
# same `build_rate_limit_dependency` convention as the post/reply routes.
logo_upload_rate_limit = build_rate_limit_dependency(
    redis_client, limit=settings.gmb_logo_upload_rate_limit_per_hour, window_seconds=3600, scope="gmb-logo-upload"
)


async def _read_capped(file: UploadFile, *, max_bytes: int) -> bytes:
    """Streams the upload in 1 MB chunks so an oversized (or size-lying) body
    is rejected before it is fully buffered — same pattern as review-service's
    and auth-service's image upload routes."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValidationException("Image exceeds the size limit")
        chunks.append(chunk)
    return b"".join(chunks)


@router.get("/gmb/locations/{location_id}/context")
async def get_context(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    context_service: BusinessContextService = Depends(get_business_context_service),
) -> dict:
    context = await context_service.get(user_id=user_id, location_id=location_id)
    return success_response(
        data=BusinessContextResponse.model_validate(context).model_dump(mode="json") if context else None
    )


@router.put("/gmb/locations/{location_id}/context")
async def upsert_context(
    location_id: uuid.UUID,
    payload: BusinessContextUpsertRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    context_service: BusinessContextService = Depends(get_business_context_service),
) -> dict:
    """Full replace of every field present in the request body. Fields the
    caller omits are left unchanged (`exclude_unset`) rather than cleared —
    an admin filling this in across several edits shouldn't have to resend
    every field each time.
    """
    context = await context_service.upsert(
        user_id=user_id,
        location_id=location_id,
        admin_id=None,  # Phase 1: no admin-service integration yet — see architecture doc, Files To Change.
        **payload.model_dump(exclude_unset=True),
    )
    return success_response(
        message="Business context saved",
        data=BusinessContextResponse.model_validate(context).model_dump(mode="json"),
    )


@router.post(
    "/gmb/locations/{location_id}/logo",
    dependencies=[Depends(logo_upload_rate_limit)],
)
async def upload_logo(
    location_id: uuid.UUID,
    file: UploadFile = File(...),
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    logo_service: GmbLogoService = Depends(get_logo_service),
) -> dict:
    """Owner-scoped, `multipart/form-data`. The stored logo is a freshly
    re-encoded, metadata-free PNG in a PRIVATE bucket — never the uploaded
    bytes, and never served (the response only says `has_logo: true`). It is
    used server-side to watermark generated post thumbnails (GMB-10D)."""
    raw = await _read_capped(file, max_bytes=settings.gmb_logo_upload_max_bytes)
    context = await logo_service.upload(user_id=user_id, location_id=location_id, raw=raw)
    return success_response(
        message="Logo updated",
        data=BusinessContextResponse.model_validate(context).model_dump(mode="json"),
    )


@router.get("/gmb/locations/{location_id}/logo")
async def get_logo(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    logo_service: GmbLogoService = Depends(get_logo_service),
) -> Response:
    """GMB-12G-4: owner-only preview of the location's logo as posts will use it
    (the processed cutout, else the normalised original). Raw `image/png` bytes
    streamed from the PRIVATE bucket — not the JSON envelope, never a URL or a
    storage key, never cacheable by a shared cache. 404 (same envelope as every
    GMB 404) when the location has no logo or is not the caller's."""
    data = await logo_service.preview(user_id=user_id, location_id=location_id)
    return Response(
        content=data,
        media_type="image/png",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.delete("/gmb/locations/{location_id}/logo")
async def delete_logo(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    logo_service: GmbLogoService = Depends(get_logo_service),
) -> dict:
    """Idempotent. Generated thumbnails that already carry the logo are not
    touched. Returns the context (or `null` if the location has none yet)."""
    context = await logo_service.remove(user_id=user_id, location_id=location_id)
    return success_response(
        message="Logo removed",
        data=BusinessContextResponse.model_validate(context).model_dump(mode="json") if context else None,
    )
