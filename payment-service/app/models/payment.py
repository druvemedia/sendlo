"""The `payment.payments` table. `subscription_id` is NULL for a pure
one-time purchase; populated for both the first subscription charge and
every renewal cycle charge."""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import PaymentStatus
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class Payment(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "payments"

    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)
    plan_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.plans.id", name="fk_payments_plan_id"),
        nullable=False,
    )
    subscription_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.subscriptions.id", name="fk_payments_subscription_id"),
        nullable=True,
        index=True,
    )
    provider_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)  # order_xxx
    provider_payment_id: Mapped[str | None] = mapped_column(String(64), nullable=True)  # pay_xxx
    provider_invoice_id: Mapped[str | None] = mapped_column(String(64), nullable=True)  # inv_xxx (subscription charges)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR", server_default="INR")
    status: Mapped[PaymentStatus] = mapped_column(
        Enum(
            PaymentStatus,
            name="payment_status_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=PaymentStatus.CREATED,
        server_default=PaymentStatus.CREATED.value,
    )
    method: Mapped[str | None] = mapped_column(String(32), nullable=True)  # card/upi/netbanking/wallet
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    captured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Set by POST /checkout/verify once Checkout.js's client-side callback
    # signature is confirmed valid. Never set anywhere else, and never
    # implies `status` changed — the webhook -> outbox worker remains the
    # only thing that ever moves `status`. Lets GET /checkout/session/{id}
    # report VERIFYING instead of leaving the frontend polling blind between
    # "widget closed" and "webhook processed".
    client_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Super Admin Control Plane project, Part J2 — additive, nullable.
    # `status` flips CAPTURED -> REFUNDED in place on refund (no separate
    # `Refund` row exists), which loses both the refunded amount and the
    # fact of *when* the refund happened unless captured here. NULL means
    # "this payment was refunded before these columns existed" (or was
    # never refunded) — revenue-summary queries treat NULL as unknown, not
    # zero. See `PaymentService.record_refunded`.
    refunded_amount: Mapped[int | None] = mapped_column(Integer, nullable=True)
    refunded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("provider_payment_id", name="uq_payments_provider_payment_id"),
        Index("ix_payments_provider_order_id", "provider_order_id"),
        Index("ix_payments_user_id_created_at", "user_id", "created_at"),
    )
