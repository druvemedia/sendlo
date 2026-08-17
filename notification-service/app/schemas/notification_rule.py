"""Request/response shapes for `/internal/rules/*` (plan §6a)."""

import uuid
from datetime import datetime

from pydantic import BaseModel


class CreateRuleRequest(BaseModel):
    notification_key: str
    trigger_type: str
    trigger_source: str
    channels: list[str]
    condition: dict | None = None
    enabled: bool = True


class UpdateRuleRequest(BaseModel):
    enabled: bool | None = None
    channels: list[str] | None = None
    condition: dict | None = None


class NotificationRuleResponse(BaseModel):
    id: uuid.UUID
    notification_key: str
    trigger_type: str
    trigger_source: str
    condition: dict | None
    channels: list[str]
    enabled: bool
    updated_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
