"""The `payment.invoices` table — a read-model mirror of Razorpay's own
Invoice objects (`InvoiceService.upsert_from_payload`, from `invoice.paid`
webhooks). We never generate our own invoice numbering or a PDF; `invoice_url`
and `provider_invoice_number` are Razorpay's own values, stored verbatim.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import InvoiceStatus
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class Invoice(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "invoices"

    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)
    subscription_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.subscriptions.id", name="fk_invoices_subscription_id"),
        nullable=True,
        index=True,
    )
    payment_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.payments.id", name="fk_invoices_payment_id"),
        nullable=True,
    )
    provider_invoice_id: Mapped[str] = mapped_column(String(64), nullable=False)  # inv_xxx
    provider_invoice_number: Mapped[str | None] = mapped_column(String(64), nullable=True)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR", server_default="INR")
    status: Mapped[InvoiceStatus] = mapped_column(
        Enum(
            InvoiceStatus,
            name="invoice_status_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=InvoiceStatus.ISSUED,
        server_default=InvoiceStatus.ISSUED.value,
    )
    invoice_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("provider_invoice_id", name="uq_invoices_provider_invoice_id"),
        Index("ix_invoices_user_id_created_at", "user_id", "created_at"),
    )
