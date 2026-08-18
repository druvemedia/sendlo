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

# The only legal `optional_channels` keys (Gate 4) — one per `Channel`
# enum member, lowercased, matching `rules_engine_service._CHANNEL_
# PREFERENCE_KEY`'s own key set. `push` is included even though no PUSH
# provider exists yet, per plan requirement that the preference structure
# already accommodate it.
KNOWN_OPTIONAL_CHANNEL_KEYS = frozenset(_DEFAULT_OPTIONAL_CHANNELS) | {"sms"}


class NotificationPreference(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "notification_preferences"

    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, unique=True)
    # Opt-in required (`false`) — plan §17 open decision #2, explicitly
    # confirmed by the user during Gate 4 (2026-08-19): new users receive
    # NO marketing notifications until they explicitly opt in.
    marketing_opt_in: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    optional_channels: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=lambda: dict(_DEFAULT_OPTIONAL_CHANNELS),
        server_default='{"email": true, "push": true, "in_app": true}',
    )
