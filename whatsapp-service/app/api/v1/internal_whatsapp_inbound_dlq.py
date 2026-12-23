"""`/api/v1/internal/whatsapp-inbound-dlq` — list and replay inbound events the consumer gave up on. Admin-service
credential only and not routed by Nginx, like every `/internal/*` route. See
`app/services/inbound_dlq_service.py` for why a replay can be repeated safely.
"""

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.api.deps import get_admin_service_caller, get_inbound_dlq_service
from app.services.inbound_dlq_service import InboundDlqService
from sendlo_shared.logging import get_logger
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller

logger = get_logger("whatsapp-service.inbound_dlq")

router = APIRouter()


class ReplayInboundDlqRequest(BaseModel):
    model_config = {"extra": "forbid"}

    event_ids: list[str] | None = Field(default=None, min_length=1, max_length=100)
    limit: int = Field(default=50, ge=1, le=100)
    dry_run: bool = True


@router.get("/whatsapp-inbound-dlq")
async def inspect_inbound_dlq(
    limit: int = Query(default=50, ge=1, le=100),
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: InboundDlqService = Depends(get_inbound_dlq_service),
) -> dict:
    return success_response(data=await service.inspect(limit=limit))


@router.post("/whatsapp-inbound-dlq/replay")
async def replay_inbound_dlq(
    payload: ReplayInboundDlqRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: InboundDlqService = Depends(get_inbound_dlq_service),
) -> dict:
    """Move events back to the inbound queue. `dry_run` defaults to true; omit `event_ids` to take the oldest
    `limit` events."""
    result = await service.replay(limit=payload.limit, event_ids=payload.event_ids, dry_run=payload.dry_run)
    logger.info(
        "whatsapp_inbound_dlq.replay",
        extra={
            "admin_user_id": caller.admin_user_id,
            "action_id": caller.action_id,
            "dry_run": payload.dry_run,
            "replayed": result["replayed"],
            "event_ids": [message["event_id"] for message in result["messages"]],
        },
    )
    return success_response(data=result, message="Dry run" if payload.dry_run else "Events replayed")
