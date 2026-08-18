"""Response shapes for `/notifications/*` (plan §6b, Gate 3) — the same
shape for list items and the single-notification detail route, since
detail carries no extra fields beyond what list already returns."""

import uuid
from datetime import datetime

from pydantic import BaseModel


class InAppNotificationResponse(BaseModel):
    id: uuid.UUID
    notification_key: str
    title: str
    body: str
    icon_url: str | None
    action_url: str | None
    is_read: bool
    read_at: datetime | None
    created_at: datetime

    model_config = {"from_attributes": True}


class UnreadCountResponse(BaseModel):
    unread_count: int


class MarkAllReadResponse(BaseModel):
    marked_read: int
