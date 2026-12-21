"""`/api/v1/review/...` — creator-JWT CRUD for locations under a business."""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import (
    get_current_user_id,
    get_gmb_service_client,
    get_location_service,
    get_unrestricted_user_id,
)
from app.schemas.location import (
    GoogleLocationLinkRequest,
    LocationCreateRequest,
    LocationResponse,
    LocationUpdateRequest,
)
from app.services.gmb_client import GmbServiceClient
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


@router.put("/locations/{location_id}/google-location")
async def link_google_location(
    location_id: uuid.UUID,
    payload: GoogleLocationLinkRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: LocationService = Depends(get_location_service),
    gmb: GmbServiceClient = Depends(get_gmb_service_client),
) -> dict:
    """Task 16: says which Google Business Profile location this is, so that QR results can be shown next to its Google
    figures. 404 unless both locations are the caller's; 502 if that can't be checked right now."""
    location = await service.link_google_location(
        user_id=user_id, location_id=location_id, gmb_location_id=payload.gmb_location_id, gmb=gmb
    )
    linked = payload.gmb_location_id is not None
    return success_response(data=_dump(location), message=f"Google location {'linked' if linked else 'unlinked'}")


@router.delete("/locations/{location_id}")
async def delete_location(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: LocationService = Depends(get_location_service),
) -> dict:
    await service.delete(user_id=user_id, location_id=location_id)
    return success_response(message="Location deleted")
