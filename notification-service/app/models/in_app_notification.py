"""`notification.in_app_notifications` — the creator-facing in-app
notification-center data (plan §5/§6b). `delivery_id` correlates back to
the unified `notification_deliveries` log; the row itself carries its own
`title`/`body` (denormalized from the rendered template at send time, not
re-rendered on every read) so the creator-facing list/unread-count queries
never need to join back to `notification_template_versions`.
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class InAppNotification(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "in_app_notifications"

    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)
    notification_key: Mapped[str] = mapped_column(String(100), nullable=False)
    delivery_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        # Unified Notifications Phase 0: SET NULL, because delivery records are kept 90 days and
        # in-app rows up to 365; an aged-out delivery must not take the user's notification with it.
        ForeignKey(
            f"{Base.metadata.schema}.notification_deliveries.id", name="fk_in_app_notifications_delivery_id",
            ondelete="SET NULL",
        ),
        nullable=True,
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    icon_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    action_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_in_app_notifications_user_unread", "user_id", "is_read", "created_at"),
        # Gate 3 audit finding: Gate 1's schema had no idempotency guard at
        # the dispatch-write level — if the dispatch worker crashed after
        # inserting this row but before marking the `notification_deliveries`
        # row SENT, the next poll tick would re-dispatch the same still-
        # PENDING delivery and create a second in-app row for it. A DB write
        # is fully within our control (unlike an external email send, which
        # can't be retroactively de-duplicated once actually sent) — so this
        # partial unique index closes the gap directly, same idiom as
        # `notification_deliveries`'s own event/campaign dedup indexes.
        Index(
            "ux_in_app_notifications_delivery_id", "delivery_id", unique=True,
            postgresql_where=delivery_id.is_not(None),
        ),
        # Unified Notifications Phase 0: the retention sweep's range scan.
        Index("ix_in_app_notifications_created_at", "created_at"),
    )
