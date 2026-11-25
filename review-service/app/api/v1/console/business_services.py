"""`/api/v1/review/businesses/{id}/services` — creator-JWT management of a
business's catalog-service adopt list.

The catalog itself (which niches/services/questions exist) is authored
through the admin-service-proxied `/internal/*` route; here the owner only
picks which of their niche's services to switch on for the public flow.
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_business_service_offering_service, get_current_user_id, get_unrestricted_user_id
from app.schemas.business_service import (
    BusinessServicesResponse,
    OfferedServiceItem,
    SetBusinessServicesRequest,
)
from app.services.business_service_offering_service import BusinessServiceOfferingService, OfferedService
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/review")


def _payload(niche_id: uuid.UUID | None, offered: list[OfferedService]) -> dict:
    return BusinessServicesResponse(
        niche_id=niche_id,
        services=[
            OfferedServiceItem(
                id=o.service.id,
                slug=o.service.slug,
                name=o.service.name,
                description=o.service.description,
                position=o.service.position,
                is_enabled=o.is_enabled,
            )
            for o in offered
        ],
    ).model_dump(mode="json")


@router.get("/businesses/{business_id}/services")
async def list_business_services(
    business_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: BusinessServiceOfferingService = Depends(get_business_service_offering_service),
) -> dict:
    niche_id, offered = await service.list_for_console(user_id=user_id, business_id=business_id)
    return success_response(data=_payload(niche_id, offered))


@router.put("/businesses/{business_id}/services")
async def set_business_services(
    business_id: uuid.UUID,
    payload: SetBusinessServicesRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: BusinessServiceOfferingService = Depends(get_business_service_offering_service),
) -> dict:
    niche_id, offered = await service.set_enabled(
        user_id=user_id,
        business_id=business_id,
        enabled_service_ids=payload.enabled_service_ids,
    )
    return success_response(data=_payload(niche_id, offered), message="Services updated")
