"""`/api/v1/review/businesses/*` — creator-JWT CRUD for the businesses a
Sendlo user collects reviews for."""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_business_service, get_current_user_id
from app.schemas.business import BusinessCreateRequest, BusinessResponse, BusinessUpdateRequest
from app.services.business_service import BusinessService
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/review")


def _dump(business) -> dict:
    return BusinessResponse.model_validate(business).model_dump(mode="json")


@router.post("/businesses")
async def create_business(
    payload: BusinessCreateRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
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
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: BusinessService = Depends(get_business_service),
) -> dict:
    business = await service.update(
        user_id=user_id, business_id=business_id, fields=payload.model_dump(exclude_unset=True)
    )
    return success_response(data=_dump(business), message="Business updated")


@router.delete("/businesses/{business_id}")
async def delete_business(
    business_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: BusinessService = Depends(get_business_service),
) -> dict:
    await service.delete(user_id=user_id, business_id=business_id)
    return success_response(message="Business deleted")
