"""`POST /api/v1/internal/events/purge` — Sendlo V1.1.3 account-deletion
saga step for webhook-service. Admin-service credential only
(`get_admin_service_caller`); not reachable through nginx (the public
location is `/api/v1/webhook` only). See `app/services/admin_purge_service.py`.

POST with an explicit body (not DELETE /users/{id}) because webhook-service
does not know Sendlo user ids — it only knows the receiving Meta account ids
the worker resolved for that user.
"""

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.api.deps import get_admin_purge_service, get_admin_service_caller
from app.services.admin_purge_service import AdminPurgeService
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()


class PurgeEventsRequest(BaseModel):
    model_config = {"extra": "forbid"}

    instagram_user_ids: list[str] = Field(default_factory=list, max_length=100)
    whatsapp_phone_number_ids: list[str] = Field(default_factory=list, max_length=100)


@router.post("/events/purge")
async def purge_events(
    payload: PurgeEventsRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPurgeService = Depends(get_admin_purge_service),
) -> dict:
    result = await service.purge_events(
        instagram_user_ids=payload.instagram_user_ids, whatsapp_phone_number_ids=payload.whatsapp_phone_number_ids
    )
    return success_response(data=result, message="Webhook events purged")
