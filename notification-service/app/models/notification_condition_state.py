"""`notification.notification_condition_states` (Unified Notifications Phase 1): whether a
condition that warrants one notification (e.g. "this Instagram account must be reconnected") is
currently unresolved for a user, so the same unresolved condition is announced once, not on every
event that repeats it.

One row per (user, condition, subject); `subject_key` names the thing the condition is about (an
Instagram account id). The rules engine flips `is_active` in the same transaction that creates
the notification, and notifies only on an inactive -> active change
(`RulesEngineService._apply_condition`). An event older than the last one applied
(`last_event_occurred_at`) changes nothing, so a late redelivery can't reopen a resolved condition.

Holds no content: ids, a condition name, a flag and times. Deleted with the user's other
notification data by the account-deletion purge.
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class NotificationConditionState(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "notification_condition_states"

    recipient_user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    condition_key: Mapped[str] = mapped_column(String(100), nullable=False)
    subject_key: Mapped[str] = mapped_column(String(150), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    last_event_occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        # Also serves lookups by user (leading column), e.g. the account-deletion purge.
        UniqueConstraint(
            "recipient_user_id", "condition_key", "subject_key", name="uq_notification_condition_states_subject"
        ),
    )
