"""Request/response shapes for `/internal/templates/*` (plan §6a)."""

import uuid
from datetime import datetime

from pydantic import BaseModel, EmailStr


class CreateTemplateRequest(BaseModel):
    notification_key: str
    channel: str
    name: str
    category: str
    preference_tier: str
    is_system: bool = False


class NotificationTemplateResponse(BaseModel):
    id: uuid.UUID
    notification_key: str
    channel: str
    name: str
    category: str
    preference_tier: str
    is_system: bool
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class CreateVersionRequest(BaseModel):
    content: dict


class NotificationTemplateVersionResponse(BaseModel):
    id: uuid.UUID
    template_id: uuid.UUID
    version_number: int
    status: str
    content: dict
    variables_used: list[str]
    created_by: uuid.UUID
    published_at: datetime | None
    created_at: datetime

    model_config = {"from_attributes": True}


class PreviewRequest(BaseModel):
    version_id: uuid.UUID | None = None
    variables: dict = {}


class TestSendRequest(BaseModel):
    to_email: EmailStr
    variables: dict = {}
