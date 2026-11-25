"""`/automation/*` CRUD routes. Thin: validate shape via Pydantic, delegate
to `AutomationService`, wrap in the standard response envelope. Every route
requires authentication; ownership (a user can only touch their own
automations) is enforced inside `AutomationService`, not here.
"""

import uuid

from fastapi import APIRouter, Depends, Query, status

from app.api.deps import get_automation_service, get_current_user_id, get_unrestricted_user_id
from app.schemas.automation import AutomationCreateRequest, AutomationResponse, AutomationUpdateRequest
from app.services.automation_service import AutomationService
from sendlo_shared.responses import success_response

router = APIRouter()


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_automation(
    payload: AutomationCreateRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: AutomationService = Depends(get_automation_service),
) -> dict:
    automation = await service.create_automation(
        user_id=user_id,
        instagram_account_id=payload.instagram_account_id,
        keyword=payload.keyword,
        match_type=payload.match_type,
        message_template=payload.message_template,
        link=payload.link,
        instagram_media_id=payload.instagram_media_id,
        priority=payload.priority,
        cooldown_seconds=payload.cooldown_seconds,
        max_triggers_per_user=payload.max_triggers_per_user,
        dry_run=payload.dry_run,
    )
    return success_response(
        message="Automation created",
        data=AutomationResponse.model_validate(automation).model_dump(mode="json"),
    )


@router.get("")
async def list_automations(
    instagram_media_id: str | None = Query(default=None),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: AutomationService = Depends(get_automation_service),
) -> dict:
    automations = await service.list_automations(user_id=user_id, instagram_media_id=instagram_media_id)
    return success_response(
        data=[AutomationResponse.model_validate(a).model_dump(mode="json") for a in automations]
    )


@router.get("/media-status")
async def get_media_status(
    instagram_media_id: list[str] = Query(default_factory=list),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: AutomationService = Depends(get_automation_service),
) -> dict:
    """Bulk lookup for a media gallery page: which of the given media IDs
    already have an automation attached. One call per gallery page instead
    of one per card — see `AutomationService.get_media_status`.

    Must stay registered before `/{automation_id}` below — FastAPI matches
    routes in registration order, and `/media-status` would otherwise be
    swallowed by the `/{automation_id}` path parameter.
    """
    status_by_media_id = await service.get_media_status(
        user_id=user_id, instagram_media_ids=instagram_media_id
    )
    return success_response(
        data={
            media_id: AutomationResponse.model_validate(automation).model_dump(mode="json")
            for media_id, automation in status_by_media_id.items()
        }
    )


@router.get("/{automation_id}")
async def get_automation(
    automation_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: AutomationService = Depends(get_automation_service),
) -> dict:
    automation = await service.get_automation(user_id=user_id, automation_id=automation_id)
    return success_response(data=AutomationResponse.model_validate(automation).model_dump(mode="json"))


@router.patch("/{automation_id}")
async def update_automation(
    automation_id: uuid.UUID,
    payload: AutomationUpdateRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: AutomationService = Depends(get_automation_service),
) -> dict:
    updates = payload.model_dump(exclude_unset=True)
    automation = await service.update_automation(user_id=user_id, automation_id=automation_id, **updates)
    return success_response(
        message="Automation updated",
        data=AutomationResponse.model_validate(automation).model_dump(mode="json"),
    )


@router.delete("/{automation_id}")
async def delete_automation(
    automation_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: AutomationService = Depends(get_automation_service),
) -> dict:
    await service.delete_automation(user_id=user_id, automation_id=automation_id)
    return success_response(message="Automation deleted")
