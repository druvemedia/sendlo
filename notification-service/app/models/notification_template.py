"""`notification.notification_templates` — one row per `(notification_key,
channel)` pair (e.g. `workflow_failed`/`EMAIL` and `workflow_failed`/`PUSH`
are two separate rows), per Notification Platform plan §5: content shape
differs per channel and each channel's publish state must be independently
manageable. The actually-live content lives on
`NotificationTemplateVersion`, not here — see that model's docstring for
why there is no `active_version_id` pointer column on this table.
"""

from sqlalchemy import Boolean, Enum, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import Channel, PreferenceTier, TemplateCategory
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class NotificationTemplate(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "notification_templates"

    notification_key: Mapped[str] = mapped_column(String(100), nullable=False)
    channel: Mapped[Channel] = mapped_column(
        Enum(
            Channel, name="notification_channel_enum", schema=Base.metadata.schema,
            native_enum=True, values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    category: Mapped[TemplateCategory] = mapped_column(
        Enum(
            TemplateCategory, name="notification_template_category_enum", schema=Base.metadata.schema,
            native_enum=True, values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
    )
    preference_tier: Mapped[PreferenceTier] = mapped_column(
        Enum(
            PreferenceTier, name="notification_preference_tier_enum", schema=Base.metadata.schema,
            native_enum=True, values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
    )
    # System templates (OTP, security) — content is editable like any other
    # template, but the row itself is never deletable and its tier can
    # never be downgraded below MANDATORY (enforced in service logic, not
    # here, matching this codebase's general no-DB-CHECK-constraint
    # convention for business rules — see e.g. `Payment.status` transitions).
    is_system: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    __table_args__ = (
        UniqueConstraint("notification_key", "channel", name="uq_notification_templates_key_channel"),
    )
