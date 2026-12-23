"""`POST /api/v1/internal/events/purge` — Sendlo V1.1.3 account-deletion
saga step for webhook-service. Admin-service credential only
(`get_admin_service_caller`); not reachable through nginx (the public
location is `/api/v1/webhook` only). See `app/services/admin_purge_service.py`.

POST with an explicit body (not DELETE /users/{id}) because webhook-service
does not know Sendlo user ids — it only knows the receiving Meta account ids
the worker resolved for that user.

`POST /api/v1/internal/events/whatsapp/requeue` (WA-2): puts WhatsApp events that
ended FAILED back in the outbox, same credential. See
`app/services/whatsapp_requeue_service.py`.

`GET /api/v1/internal/events/whatsapp/held` (WA-3): how many events wait for a
disconnected number, never their content.
"""

from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_admin_purge_service, get_admin_service_caller, get_whatsapp_requeue_service
from app.db.session import get_db
from app.repositories.event_repository import EventRepository
from app.services.admin_purge_service import AdminPurgeService
from app.services.whatsapp_requeue_service import WhatsAppRequeueService
from sendlo_shared.logging import get_logger
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller

logger = get_logger("webhook-service.internal_events")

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


class RequeueWhatsAppEventsRequest(BaseModel):
    model_config = {"extra": "forbid"}

    phone_number_ids: list[str] | None = Field(default=None, min_length=1, max_length=100)
    created_from: datetime | None = None
    created_to: datetime | None = None
    # Off by default: delivering messages received while the owner had disconnected the number is a separate decision.
    include_disconnected: bool = False
    limit: int = Field(default=100, ge=1, le=500)
    dry_run: bool = True


@router.post("/events/whatsapp/requeue")
async def requeue_whatsapp_events(
    payload: RequeueWhatsAppEventsRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: WhatsAppRequeueService = Depends(get_whatsapp_requeue_service),
) -> dict:
    result = await service.requeue(**payload.model_dump())
    logger.info(
        "whatsapp_events.requeue",
        extra={
            "admin_user_id": caller.admin_user_id,
            "action_id": caller.action_id,
            "dry_run": payload.dry_run,
            "requeued": result["requeued"],
            "event_ids": result["event_ids"],
        },
    )
    return success_response(data=result, message="Dry run" if payload.dry_run else "Events requeued")


@router.get("/events/whatsapp/held")
async def list_held_whatsapp_events(
    caller: AdminServiceCaller = Depends(get_admin_service_caller), db: AsyncSession = Depends(get_db)
) -> dict:
    held = await EventRepository(db).summarize_held()
    return success_response(
        data=[
            {
                "phone_number_id": phone_number_id,
                "whatsapp_account_id": str(account_id),
                "held": count,
                "oldest_received_at": oldest.isoformat(),
            }
            for phone_number_id, account_id, count, oldest in held
        ]
    )
