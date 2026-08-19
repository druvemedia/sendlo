"""`/api/v1/internal/rules` — admin-scoped rule CRUD (plan §6a). Consumed
exclusively by admin-service."""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_admin_service_caller, get_notification_rule_service
from app.models.enums import TriggerType
from app.schemas.notification_rule import CreateRuleRequest, NotificationRuleResponse, UpdateRuleRequest
from app.services.notification_rule_service import NotificationRuleService
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.responses import ResponseMetadata, success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()


@router.get("/rules")
async def list_rules(
    page: int = 1,
    page_size: int = 25,
    trigger_type: str | None = None,
    enabled: bool | None = None,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationRuleService = Depends(get_notification_rule_service),
) -> dict:
    trigger_type_filter = None
    if trigger_type:
        try:
            trigger_type_filter = TriggerType(trigger_type)
        except ValueError as exc:
            raise ValidationException(f"Invalid trigger_type {trigger_type!r}") from exc

    items, total = await service.list_rules(
        offset=(page - 1) * page_size, limit=page_size, trigger_type=trigger_type_filter, enabled=enabled
    )
    data = [NotificationRuleResponse.model_validate(item).model_dump(mode="json") for item in items]
    return success_response(data=data, metadata=ResponseMetadata(page=page, page_size=page_size, total=total))


@router.post("/rules")
async def create_rule(
    payload: CreateRuleRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationRuleService = Depends(get_notification_rule_service),
) -> dict:
    try:
        trigger_type = TriggerType(payload.trigger_type)
    except ValueError as exc:
        raise ValidationException(f"Invalid trigger_type {payload.trigger_type!r}") from exc

    rule = await service.create_rule(
        notification_key=payload.notification_key, trigger_type=trigger_type, trigger_source=payload.trigger_source,
        channels=payload.channels, condition=payload.condition, enabled=payload.enabled,
    )
    return success_response(data=NotificationRuleResponse.model_validate(rule).model_dump(mode="json"), message="Rule created")


@router.get("/rules/{rule_id}")
async def get_rule(
    rule_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationRuleService = Depends(get_notification_rule_service),
) -> dict:
    rule = await service.get_rule(rule_id)
    return success_response(data=NotificationRuleResponse.model_validate(rule).model_dump(mode="json"))


@router.patch("/rules/{rule_id}")
async def update_rule(
    rule_id: uuid.UUID,
    payload: UpdateRuleRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationRuleService = Depends(get_notification_rule_service),
) -> dict:
    rule = await service.update_rule(
        rule_id=rule_id, enabled=payload.enabled, channels=payload.channels, condition=payload.condition,
        updated_by=uuid.UUID(caller.admin_user_id),
    )
    return success_response(data=NotificationRuleResponse.model_validate(rule).model_dump(mode="json"), message="Rule updated")
