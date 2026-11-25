"""`/message-templates/*` CRUD routes — Foundation Sprint, Feature 3. Same
shape as `app/api/v1/automation.py`: thin, validate via Pydantic, delegate
to `MessageTemplateService`, wrap in the standard response envelope.
Ownership is enforced inside the service, not here.
"""

import uuid

from fastapi import APIRouter, Depends, status

from app.api.deps import get_current_user_id, get_message_template_service, get_unrestricted_user_id
from app.schemas.message_template import (
    MessageTemplateCreateRequest,
    MessageTemplateResponse,
    MessageTemplateUpdateRequest,
)
from app.services.message_template_service import MessageTemplateService
from sendlo_shared.responses import success_response

router = APIRouter()


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_template(
    payload: MessageTemplateCreateRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: MessageTemplateService = Depends(get_message_template_service),
) -> dict:
    template = await service.create_template(
        user_id=user_id, name=payload.name, content=payload.content, type=payload.type
    )
    return success_response(
        message="Template created",
        data=MessageTemplateResponse.model_validate(template).model_dump(mode="json"),
    )


@router.get("")
async def list_templates(
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: MessageTemplateService = Depends(get_message_template_service),
) -> dict:
    templates = await service.list_templates(user_id=user_id)
    return success_response(
        data=[MessageTemplateResponse.model_validate(t).model_dump(mode="json") for t in templates]
    )


@router.get("/{template_id}")
async def get_template(
    template_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: MessageTemplateService = Depends(get_message_template_service),
) -> dict:
    template = await service.get_template(user_id=user_id, template_id=template_id)
    return success_response(data=MessageTemplateResponse.model_validate(template).model_dump(mode="json"))


@router.patch("/{template_id}")
async def update_template(
    template_id: uuid.UUID,
    payload: MessageTemplateUpdateRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: MessageTemplateService = Depends(get_message_template_service),
) -> dict:
    updates = payload.model_dump(exclude_unset=True)
    template = await service.update_template(user_id=user_id, template_id=template_id, **updates)
    return success_response(
        message="Template updated",
        data=MessageTemplateResponse.model_validate(template).model_dump(mode="json"),
    )


@router.delete("/{template_id}")
async def delete_template(
    template_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: MessageTemplateService = Depends(get_message_template_service),
) -> dict:
    await service.delete_template(user_id=user_id, template_id=template_id)
    return success_response(message="Template deleted")
