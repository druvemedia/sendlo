"""`/gmb/accounts/{id}/locations` and `/gmb/locations/{id}/enable|disable` routes."""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_current_user_id, get_location_service
from app.schemas.location import GmbLocationResponse
from app.services.location_service import LocationService
from sendlo_shared.responses import success_response

router = APIRouter()


@router.get("/gmb/accounts/{account_id}/locations")
async def list_locations(
    account_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    location_service: LocationService = Depends(get_location_service),
) -> dict:
    """Discover (live from Google) and list every location reachable via
    this connected account. Upserts as it goes, so calling this repeatedly
    is safe and keeps stored location metadata current.
    """
    locations = await location_service.discover_locations(user_id=user_id, account_id=account_id)
    return success_response(
        data=[GmbLocationResponse.model_validate(l).model_dump(mode="json") for l in locations]
    )


@router.post("/gmb/locations/{location_id}/enable")
async def enable_location(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    location_service: LocationService = Depends(get_location_service),
) -> dict:
    """Opt a discovered location into automation. Review sync / AI
    generation (Phase 2+) only ever acts on enabled locations.
    """
    location = await location_service.enable_location(user_id=user_id, location_id=location_id)
    return success_response(
        message="Location enabled",
        data=GmbLocationResponse.model_validate(location).model_dump(mode="json"),
    )


@router.post("/gmb/locations/{location_id}/disable")
async def disable_location(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    location_service: LocationService = Depends(get_location_service),
) -> dict:
    location = await location_service.disable_location(user_id=user_id, location_id=location_id)
    return success_response(
        message="Location disabled",
        data=GmbLocationResponse.model_validate(location).model_dump(mode="json"),
    )
