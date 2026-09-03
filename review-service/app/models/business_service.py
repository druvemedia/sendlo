"""The `review.business_services` table: which catalog `Service`s a
`Business` offers, and whether each is currently enabled for the public
review flow.

This is an *adopt list* — RC-2 businesses pick from the catalog for their
niche; they don't author their own questions (that's a later phase). The
model class is `BusinessServiceOffering` to avoid colliding with the
`BusinessService` application-service class.
"""

import uuid

from sqlalchemy import Boolean, ForeignKey, Index, Integer, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class BusinessServiceOffering(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One catalog service a business has adopted."""

    __tablename__ = "business_services"

    business_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False
    )
    service_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("services.id", ondelete="CASCADE"), nullable=False
    )
    is_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    __table_args__ = (
        UniqueConstraint("business_id", "service_id", name="uq_review_business_services_business_service"),
        Index("ix_review_business_services_business_id", "business_id"),
    )
