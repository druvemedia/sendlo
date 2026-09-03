"""The `review.services` table: a service offered within a niche (e.g.
"Haircut", "Hair Colour" under "Beauty Salon").

Catalog-level. A business adopts a subset via `business_services`. A
service's questionnaire is its `QuestionSet` -> the currently `PUBLISHED`
`QuestionSetVersion`.
"""

import uuid

from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class Service(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One catalog service under a `Niche`."""

    __tablename__ = "services"

    niche_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("niches.id", ondelete="CASCADE"), nullable=False
    )
    slug: Mapped[str] = mapped_column(String(120), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        UniqueConstraint("niche_id", "slug", name="uq_review_services_niche_slug"),
        Index("ix_review_services_niche_id", "niche_id"),
    )
