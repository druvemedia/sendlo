"""`/api/v1/review/...` — creator-JWT CRUD for locations under a business."""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_current_user_id, get_location_service, get_unrestricted_user_id
from app.schemas.location import LocationCreateRequest, LocationResponse, LocationUpdateRequest
from app.services.location_service import LocationService
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/review")


def _dump(location) -> dict:
    return LocationResponse.model_validate(location).model_dump(mode="json")


@router.post("/businesses/{business_id}/locations")
async def create_location(
    business_id: uuid.UUID,
    payload: LocationCreateRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: LocationService = Depends(get_location_service),
) -> dict:
    location = await service.create(
        user_id=user_id,
        business_id=business_id,
        name=payload.name,
        address=payload.address,
        area_served=payload.area_served,
        google_review_url=payload.google_review_url,
    )
    return success_response(data=_dump(location), message="Location created")


@router.get("/businesses/{business_id}/locations")
async def list_locations(
    business_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: LocationService = Depends(get_location_service),
) -> dict:
    locations = await service.list(user_id=user_id, business_id=business_id)
    return success_response(data=[_dump(loc) for loc in locations])


@router.get("/locations/{location_id}")
async def get_location(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: LocationService = Depends(get_location_service),
) -> dict:
    location = await service.get(user_id=user_id, location_id=location_id)
    return success_response(data=_dump(location))


@router.patch("/locations/{location_id}")
async def update_location(
    location_id: uuid.UUID,
    payload: LocationUpdateRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: LocationService = Depends(get_location_service),
) -> dict:
    location = await service.update(
        user_id=user_id, location_id=location_id, fields=payload.model_dump(exclude_unset=True)
    )
    return success_response(data=_dump(location), message="Location updated")


@router.delete("/locations/{location_id}")
async def delete_location(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: LocationService = Depends(get_location_service),
) -> dict:
    await service.delete(user_id=user_id, location_id=location_id)
    return success_response(message="Location deleted")
