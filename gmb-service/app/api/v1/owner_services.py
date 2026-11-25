"""GMB-11G: owner service catalog routes.

  GET    /gmb/locations/{location_id}/services        merged read-only view (Google + owner)
  POST   /gmb/locations/{location_id}/owner-services  add one or many (a pasted list)
  PATCH  /gmb/owner-services/{owner_service_id}       rename / describe / (de)activate
  DELETE /gmb/owner-services/{owner_service_id}       remove

Ownership always resolves through the existing user -> account -> location chain
(404 otherwise); bodies forbid extra fields. Google services are read-only here:
owner services are Sendlo data and are never written to Google.
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_current_user_id, get_owner_service_service, get_unrestricted_user_id
from app.core.config import get_settings
from app.core.redis import redis_client
from app.schemas.owner_service import (
    OwnerServiceResponse,
    OwnerServicesCreateRequest,
    OwnerServiceUpdateRequest,
)
from app.services.gmb_owner_service_service import GmbOwnerServiceService
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import success_response

router = APIRouter()
settings = get_settings()

# DB-only writes (no Google call); one shared per-user scope for every write.
owner_services_write_rate_limit = build_rate_limit_dependency(
    redis_client, limit=settings.gmb_owner_services_write_rate_limit_per_minute, window_seconds=60,
    scope="gmb-owner-services-write",
)


@router.get("/gmb/locations/{location_id}/services")
async def get_services(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbOwnerServiceService = Depends(get_owner_service_service),
) -> dict:
    view = await service.view(user_id=user_id, location_id=location_id)
    return success_response(data=view.model_dump(mode="json"))


@router.post("/gmb/locations/{location_id}/owner-services", dependencies=[Depends(owner_services_write_rate_limit)])
async def create_owner_services(
    location_id: uuid.UUID,
    body: OwnerServicesCreateRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbOwnerServiceService = Depends(get_owner_service_service),
) -> dict:
    result = await service.create(user_id=user_id, location_id=location_id, items=body.items)
    return success_response(message="Services saved", data=result.model_dump(mode="json"))


@router.patch("/gmb/owner-services/{owner_service_id}", dependencies=[Depends(owner_services_write_rate_limit)])
async def update_owner_service(
    owner_service_id: uuid.UUID,
    body: OwnerServiceUpdateRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbOwnerServiceService = Depends(get_owner_service_service),
) -> dict:
    changes = {f: getattr(body, f) for f in body.model_fields_set}
    row = await service.update(user_id=user_id, owner_service_id=owner_service_id, changes=changes)
    return success_response(message="Service updated", data=OwnerServiceResponse.model_validate(row).model_dump(mode="json"))


@router.delete("/gmb/owner-services/{owner_service_id}", dependencies=[Depends(owner_services_write_rate_limit)])
async def delete_owner_service(
    owner_service_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbOwnerServiceService = Depends(get_owner_service_service),
) -> dict:
    await service.delete(user_id=user_id, owner_service_id=owner_service_id)
    return success_response(message="Service deleted", data=None)
