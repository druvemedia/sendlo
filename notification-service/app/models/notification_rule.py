"""`notification.notification_rules` — the data-driven `event/scheduled-check
-> notification_key -> channels[]` mapping (plan §5/§7), what makes
"workflow.execution.failed -> workflow_failed -> email+push+in-app"
admin-editable instead of hardcoded per-service. `trigger_type=EVENT` rows
match a RabbitMQ event's `event_name` (`trigger_source`); `trigger_type=
SCHEDULED_CHECK` rows match a fixed poller check identifier (`trigger_source`)
for the three confirmed-missing "-soon" warnings (subscription expiring,
Instagram token expiring, usage threshold) that have no real domain event to
consume — see plan §1.2/§7.
"""

import uuid

from sqlalchemy import Boolean, Enum, Index, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import TriggerType
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class NotificationRule(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "notification_rules"

    notification_key: Mapped[str] = mapped_column(String(100), nullable=False)
    trigger_type: Mapped[TriggerType] = mapped_column(
        Enum(
            TriggerType, name="notification_trigger_type_enum", schema=Base.metadata.schema,
            native_enum=True, values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
    )
    # EVENT: the domain event's `event_name` (e.g. "subscription.expired").
    # SCHEDULED_CHECK: a fixed check identifier (e.g.
    # "subscription_expiring_soon") interpreted by that check's own handler
    # code, not a generic rule-condition evaluator — no eval/DSL surface.
    trigger_source: Mapped[str] = mapped_column(String(150), nullable=False)
    condition: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    channels: Mapped[list] = mapped_column(JSONB, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    updated_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)

    __table_args__ = (
        Index("ix_notification_rules_trigger", "trigger_type", "trigger_source"),
    )
