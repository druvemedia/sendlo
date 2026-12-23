"""Response shapes for `/notifications/*` (plan §6b, Gate 3) — the same
shape for list items and the single-notification detail route, since
detail carries no extra fields beyond what list already returns."""

import uuid
from datetime import datetime

from pydantic import BaseModel

from app.core.notification_categories import NotificationGroup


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
    # R1: the website group of the notification's IN_APP template (`app/core/notification_categories.py`); `None`
    # when that template is gone. Not a column: set from the template by the route.
    category: NotificationGroup | None = None

    model_config = {"from_attributes": True}

    @classmethod
    def of(cls, notification, category: NotificationGroup | None) -> "InAppNotificationResponse":
        return cls.model_validate(notification).model_copy(update={"category": category})


class UnreadCountResponse(BaseModel):
    unread_count: int
    # R1: unread notifications per website group, every group present (0 included). Notifications whose template
    # is gone count in `unread_count` only, so these can add up to less than it.
    by_category: dict[NotificationGroup, int] | None = None


class MarkAllReadResponse(BaseModel):
    marked_read: int
