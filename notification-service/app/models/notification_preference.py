"""`notification.notification_preferences` — the OPTIONAL/MARKETING-tier
opt-in/opt-out state (plan H8/§5). MANDATORY-tier notifications are never
subject to this table — the dispatch worker sends them unconditionally
regardless of what a (or no) preference row says, so a missing/misconfigured
row can never accidentally suppress a security-critical notification.
"""

import uuid

from sqlalchemy import Boolean
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin

_DEFAULT_OPTIONAL_CHANNELS = {"email": True, "push": True, "in_app": True}


class NotificationPreference(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "notification_preferences"

    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, unique=True)
    # Explicit opt-in default (`false`) — see plan §17, open decision #2:
    # this is a legal/compliance call, not a technical one, flagged for
    # confirmation before this default is relied upon in production.
    marketing_opt_in: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    optional_channels: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=lambda: dict(_DEFAULT_OPTIONAL_CHANNELS),
        server_default='{"email": true, "push": true, "in_app": true}',
    )
