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
from app.models.enums import RenewalMode, SubscriptionStatus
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

    # Payment Service 2.0: AUTO (a real Razorpay Subscription,
    # provider_subscription_id populated) vs. MANUAL (no Razorpay
    # Subscription object at all — a one-time order, renewed by paying
    # again). Chosen at checkout time.
    renewal_mode: Mapped[RenewalMode] = mapped_column(
        Enum(
            RenewalMode,
            name="renewal_mode_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=RenewalMode.AUTO,
        server_default=RenewalMode.AUTO.value,
    )
    # Set when status transitions to PAST_DUE (either AUTO's mark_past_due
    # or MANUAL's expiry sweep) to `current_period_end + grace_period_days`;
    # cleared back to NULL on reactivation. Stored explicitly rather than
    # recomputed from current_period_end everywhere it's needed, so a
    # billing page can show "grace ends in N days" off this one column.
    grace_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Set by POST /checkout/verify once Checkout.js's client-side callback
    # signature is confirmed valid — same role as Payment.client_verified_at,
    # for the subscription checkout path. Never implies `status` changed.
    client_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Payment Service 2.0, Phase 5: a scheduled plan change effective at the
    # next billing cycle — deliberately independent of `cancel_at_period_end`
    # (a scheduled plan change and a scheduled real cancellation are two
    # separate concepts, each with its own sweep). MANUAL: consulted at the
    # next renewal charge. AUTO: consulted by `subscription_worker`'s
    # `list_auto_plan_change_due` sweep.
    pending_plan_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.plans.id", name="fk_subscriptions_pending_plan_id"),
        nullable=True,
    )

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
