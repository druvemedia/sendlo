"""The `payment.subscriptions` table.

`status` never optimistically moves to `TRIAL`/`ACTIVE` at creation time —
it starts `PENDING` and only a Razorpay webhook (`subscription.authenticated`)
moves it forward (see `SubscriptionService`/plan deviation #7). One
non-terminal subscription per user is enforced by the partial unique index
below (plan deviation #4).
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, Index, String
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import SubscriptionStatus
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class Subscription(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "subscriptions"

    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)
    plan_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.plans.id", name="fk_subscriptions_plan_id"),
        nullable=False,
        index=True,
    )
    # sub_xxx — populated synchronously at creation (SubscriptionService
    # always has Razorpay's response in hand before the local row commits),
    # kept nullable defensively to match the "id from an external call may
    # not exist yet" idiom used elsewhere in this codebase.
    provider_subscription_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    status: Mapped[SubscriptionStatus] = mapped_column(
        Enum(
            SubscriptionStatus,
            name="subscription_status_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=SubscriptionStatus.PENDING,
        server_default=SubscriptionStatus.PENDING.value,
    )
    trial_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    current_period_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    current_period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancel_at_period_end: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Razorpay's hosted mandate-authorization checkout link (`short_url` on
    # the create-subscription response) — handed to the user to complete
    # checkout, and what the guided live-verification step uses.
    short_url: Mapped[str | None] = mapped_column(String(512), nullable=True)

    __table_args__ = (
        Index(
            "uq_subscriptions_provider_subscription_id",
            "provider_subscription_id",
            unique=True,
            postgresql_where=provider_subscription_id.is_not(None),
        ),
        # Plan deviation #4: one non-terminal subscription per user.
        Index(
            "ux_subscriptions_user_active",
            "user_id",
            unique=True,
            postgresql_where=status.in_(
                [
                    SubscriptionStatus.PENDING,
                    SubscriptionStatus.TRIAL,
                    SubscriptionStatus.ACTIVE,
                    SubscriptionStatus.PAST_DUE,
                ]
            ),
        ),
        Index("ix_subscriptions_user_status", "user_id", "status"),
    )
