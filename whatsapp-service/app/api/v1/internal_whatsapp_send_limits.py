"""`/api/v1/internal/whatsapp/send-limits` (WA-3): the admin's send limits, admin-service credential only.

`null` means "use the environment's default"; `0` turns a limit off. Changes apply to the next reply.
"""

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_admin_service_caller
from app.db.session import get_db
from app.services.send_limits import SendLimits, default_send_limits, load_send_limits, save_send_limits
from sendlo_shared.logging import get_logger
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller

logger = get_logger("whatsapp-service.internal_send_limits")

router = APIRouter()

_MAX = 1_000_000


class SendLimitsRequest(BaseModel):
    """All three are required, so a request always states the complete result."""

    model_config = {"extra": "forbid"}

    per_conversation_per_minute: int | None = Field(ge=0, le=_MAX)
    per_user_per_minute: int | None = Field(ge=0, le=_MAX)
    per_number_per_day: int | None = Field(ge=0, le=_MAX)


def _body(effective: SendLimits) -> dict:
    return {"effective": effective._asdict(), "defaults": default_send_limits()._asdict()}


@router.get("/whatsapp/send-limits")
async def get_send_limits(
    caller: AdminServiceCaller = Depends(get_admin_service_caller), db: AsyncSession = Depends(get_db)
) -> dict:
    return success_response(data=_body(await load_send_limits(db)))


@router.put("/whatsapp/send-limits")
async def put_send_limits(
    payload: SendLimitsRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    db: AsyncSession = Depends(get_db),
) -> dict:
    before = await load_send_limits(db)
    await save_send_limits(db, **payload.model_dump(), updated_by=caller.admin_user_id)
    after = await load_send_limits(db)
    await db.commit()
    logger.info(
        "whatsapp_send_limits.changed",
        extra={
            "admin_user_id": caller.admin_user_id,
            "action_id": caller.action_id,
            "before": before._asdict(),
            "after": after._asdict(),
        },
    )
    return success_response(data=_body(after), message="Send limits updated")
