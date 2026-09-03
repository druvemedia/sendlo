"""The `review.niches` table: a business category in the questionnaire
catalog (e.g. "Beauty Salon", "Restaurant").

Catalog rows are system-defined templates — a business points at a niche
via `businesses.niche_id` and then adopts a subset of the niche's services
(`business_services`). The catalog is seeded / managed through the
admin-service-proxied `/internal/*` bulk endpoint, never authored from the
public surface.
"""

from sqlalchemy import Boolean, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class Niche(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One business category in the questionnaire catalog."""

    __tablename__ = "niches"

    slug: Mapped[str] = mapped_column(String(120), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (UniqueConstraint("slug", name="uq_review_niches_slug"),)
