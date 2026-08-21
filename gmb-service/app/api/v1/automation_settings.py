"""`/gmb/locations/{id}/automation` routes."""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_automation_settings_service, get_current_user_id
from app.schemas.automation_settings import AutomationSettingsResponse, AutomationSettingsUpdateRequest
from app.services.automation_settings_service import AutomationSettingsService
from sendlo_shared.responses import success_response

router = APIRouter()


@router.get("/gmb/locations/{location_id}/automation")
async def get_automation_settings(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    settings_service: AutomationSettingsService = Depends(get_automation_settings_service),
) -> dict:
    settings = await settings_service.get(user_id=user_id, location_id=location_id)
    return success_response(data=AutomationSettingsResponse.model_validate(settings).model_dump(mode="json"))


@router.put("/gmb/locations/{location_id}/automation")
async def update_automation_settings(
    location_id: uuid.UUID,
    payload: AutomationSettingsUpdateRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
    settings_service: AutomationSettingsService = Depends(get_automation_settings_service),
) -> dict:
    settings = await settings_service.update(
        user_id=user_id,
        location_id=location_id,
        status=payload.status,
        auto_reply_min_rating=payload.auto_reply_min_rating,
        auto_reply_max_rating=payload.auto_reply_max_rating,
    )
    return success_response(
        message="Automation settings saved",
        data=AutomationSettingsResponse.model_validate(settings).model_dump(mode="json"),
    )
