"""`/api/v1/review/businesses/*` — creator-JWT CRUD for the businesses a
Sendlo user collects reviews for, plus branding image (logo + welcome/
banner) upload and removal.

Image uploads are `multipart/form-data`, the one deliberate exception to
this router's otherwise-pure-JSON shape — binary bytes cannot travel in a
JSON body. There is no corresponding `GET .../logo` or `GET
.../welcome-image`: the browser loads the stored image directly from the
public URL returned here (and from the public collector's landing
response), never through review-service.
"""

import uuid

from fastapi import APIRouter, Depends, File, UploadFile

from app.api.deps import (
    business_image_upload_rate_limit,
    get_business_service,
    get_current_user_id,
    get_unrestricted_user_id,
)
from app.core.config import get_settings
from app.schemas.business import BusinessCreateRequest, BusinessResponse, BusinessUpdateRequest
from app.services.business_service import BusinessService
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/review")
settings = get_settings()


def _dump(business) -> dict:
    return BusinessResponse.model_validate(business).model_dump(mode="json")


@router.post("/businesses")
async def create_business(
    payload: BusinessCreateRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: BusinessService = Depends(get_business_service),
) -> dict:
    business = await service.create(
        user_id=user_id,
        name=payload.name,
        description=payload.description,
        niche=payload.niche,
        niche_id=payload.niche_id,
    )
    return success_response(data=_dump(business), message="Business created")


@router.get("/businesses")
async def list_businesses(
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: BusinessService = Depends(get_business_service),
) -> dict:
    businesses = await service.list(user_id=user_id)
    return success_response(data=[_dump(b) for b in businesses])


@router.get("/businesses/{business_id}")
async def get_business(
    business_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: BusinessService = Depends(get_business_service),
) -> dict:
    business = await service.get(user_id=user_id, business_id=business_id)
    return success_response(data=_dump(business))


@router.patch("/businesses/{business_id}")
async def update_business(
    business_id: uuid.UUID,
    payload: BusinessUpdateRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: BusinessService = Depends(get_business_service),
) -> dict:
    business = await service.update(
        user_id=user_id, business_id=business_id, fields=payload.model_dump(exclude_unset=True)
    )
    return success_response(data=_dump(business), message="Business updated")


@router.delete("/businesses/{business_id}")
async def delete_business(
    business_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: BusinessService = Depends(get_business_service),
) -> dict:
    await service.delete(user_id=user_id, business_id=business_id)
    return success_response(message="Business deleted")


async def _read_capped(file: UploadFile, *, max_bytes: int) -> bytes:
    """Streams the upload in chunks so an oversized/lying-about-its-size
    file is rejected before it's fully buffered in memory — same pattern as
    auth-service's `_read_capped` for avatar uploads.
    """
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


@router.post(
    "/businesses/{business_id}/logo",
    dependencies=[Depends(business_image_upload_rate_limit)],
)
async def upload_business_logo(
    business_id: uuid.UUID,
    file: UploadFile = File(...),
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: BusinessService = Depends(get_business_service),
) -> dict:
    raw_bytes = await _read_capped(file, max_bytes=settings.business_image_max_bytes)
    business = await service.upload_logo(user_id=user_id, business_id=business_id, raw_bytes=raw_bytes)
    return success_response(message="Logo updated", data=_dump(business))


@router.delete("/businesses/{business_id}/logo")
async def delete_business_logo(
    business_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: BusinessService = Depends(get_business_service),
) -> dict:
    business = await service.remove_logo(user_id=user_id, business_id=business_id)
    return success_response(message="Logo removed", data=_dump(business))


@router.post(
    "/businesses/{business_id}/welcome-image",
    dependencies=[Depends(business_image_upload_rate_limit)],
)
async def upload_business_welcome_image(
    business_id: uuid.UUID,
    file: UploadFile = File(...),
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: BusinessService = Depends(get_business_service),
) -> dict:
    raw_bytes = await _read_capped(file, max_bytes=settings.business_image_max_bytes)
    business = await service.upload_welcome_image(
        user_id=user_id, business_id=business_id, raw_bytes=raw_bytes
    )
    return success_response(message="Welcome image updated", data=_dump(business))


@router.delete("/businesses/{business_id}/welcome-image")
async def delete_business_welcome_image(
    business_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: BusinessService = Depends(get_business_service),
) -> dict:
    business = await service.remove_welcome_image(user_id=user_id, business_id=business_id)
    return success_response(message="Welcome image removed", data=_dump(business))
