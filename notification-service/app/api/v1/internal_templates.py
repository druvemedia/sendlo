"""`/api/v1/internal/templates` — admin-scoped template/version CRUD +
publish/rollback/preview/test-send (plan §6a). Consumed exclusively by
admin-service."""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_admin_service_caller, get_notification_template_service
from app.models.enums import Channel, PreferenceTier, TemplateCategory
from app.schemas.notification_delivery import NotificationDeliveryResponse
from app.schemas.notification_template import (
    CreateTemplateRequest,
    CreateVersionRequest,
    NotificationTemplateResponse,
    NotificationTemplateVersionResponse,
    PreviewRequest,
    TestSendRequest,
)
from app.services.notification_template_service import NotificationTemplateService
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.responses import ResponseMetadata, success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()


def _to_enum(enum_cls, raw: str, field: str):
    try:
        return enum_cls(raw)
    except ValueError as exc:
        raise ValidationException(f"Invalid {field} {raw!r}") from exc


@router.get("/templates")
async def list_templates(
    page: int = 1,
    page_size: int = 25,
    category: str | None = None,
    channel: str | None = None,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationTemplateService = Depends(get_notification_template_service),
) -> dict:
    items, total = await service.list_templates(
        offset=(page - 1) * page_size,
        limit=page_size,
        category=_to_enum(TemplateCategory, category, "category") if category else None,
        channel=_to_enum(Channel, channel, "channel") if channel else None,
    )
    data = [NotificationTemplateResponse.model_validate(item).model_dump(mode="json") for item in items]
    return success_response(data=data, metadata=ResponseMetadata(page=page, page_size=page_size, total=total))


@router.post("/templates")
async def create_template(
    payload: CreateTemplateRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationTemplateService = Depends(get_notification_template_service),
) -> dict:
    template = await service.create_template(
        notification_key=payload.notification_key,
        channel=_to_enum(Channel, payload.channel, "channel"),
        name=payload.name,
        category=_to_enum(TemplateCategory, payload.category, "category"),
        preference_tier=_to_enum(PreferenceTier, payload.preference_tier, "preference_tier"),
        is_system=payload.is_system,
    )
    return success_response(
        data=NotificationTemplateResponse.model_validate(template).model_dump(mode="json"), message="Template created"
    )


@router.get("/templates/{template_id}")
async def get_template(
    template_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationTemplateService = Depends(get_notification_template_service),
) -> dict:
    template = await service.get_template(template_id)
    return success_response(data=NotificationTemplateResponse.model_validate(template).model_dump(mode="json"))


@router.get("/templates/{template_id}/versions")
async def list_versions(
    template_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationTemplateService = Depends(get_notification_template_service),
) -> dict:
    versions = await service.list_versions(template_id)
    data = [NotificationTemplateVersionResponse.model_validate(v).model_dump(mode="json") for v in versions]
    return success_response(data=data)


@router.post("/templates/{template_id}/versions")
async def create_version(
    template_id: uuid.UUID,
    payload: CreateVersionRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationTemplateService = Depends(get_notification_template_service),
) -> dict:
    version = await service.create_version(
        template_id=template_id, content=payload.content, created_by=uuid.UUID(caller.admin_user_id)
    )
    return success_response(
        data=NotificationTemplateVersionResponse.model_validate(version).model_dump(mode="json"),
        message="Draft version created",
    )


@router.post("/templates/{template_id}/versions/{version_id}/publish")
async def publish_version(
    template_id: uuid.UUID,
    version_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationTemplateService = Depends(get_notification_template_service),
) -> dict:
    version = await service.publish_version(template_id=template_id, version_id=version_id)
    return success_response(
        data=NotificationTemplateVersionResponse.model_validate(version).model_dump(mode="json"),
        message="Version published",
    )


@router.post("/templates/{template_id}/versions/{version_id}/rollback")
async def rollback_version(
    template_id: uuid.UUID,
    version_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationTemplateService = Depends(get_notification_template_service),
) -> dict:
    version = await service.rollback_to_version(
        template_id=template_id, version_id=version_id, created_by=uuid.UUID(caller.admin_user_id)
    )
    return success_response(
        data=NotificationTemplateVersionResponse.model_validate(version).model_dump(mode="json"),
        message="Rolled back (published as a new version)",
    )


@router.post("/templates/{template_id}/preview")
async def preview_template(
    template_id: uuid.UUID,
    payload: PreviewRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationTemplateService = Depends(get_notification_template_service),
) -> dict:
    result = await service.preview(template_id=template_id, version_id=payload.version_id, variables=payload.variables)
    return success_response(data=result)


@router.post("/templates/{template_id}/test-send")
async def test_send_template(
    template_id: uuid.UUID,
    payload: TestSendRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationTemplateService = Depends(get_notification_template_service),
) -> dict:
    delivery = await service.test_send(
        template_id=template_id, admin_user_id=uuid.UUID(caller.admin_user_id), to_email=payload.to_email,
        variables=payload.variables,
    )
    return success_response(
        data=NotificationDeliveryResponse.model_validate(delivery).model_dump(mode="json"), message="Test send attempted"
    )
