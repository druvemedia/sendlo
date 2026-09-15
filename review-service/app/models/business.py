"""The `review.businesses` table: a business a Sendlo user owns and collects
reviews for.

Scoped to a flat `user_id` (no DB foreign key to `auth.users` — same
cross-schema convention as every other service in this codebase). "A
business" is a first-class Review Collector entity rather than being
conflated with the user account, so a later `workspace_id` backfill
(ADR-0008) is invisible to API clients — the ownership dimension the API
exposes is already `business`, not `user`.
"""

import uuid

from sqlalchemy import Boolean, ForeignKey, Index, String, Text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class Business(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One business owned by one Sendlo user."""

    __tablename__ = "businesses"

    # No DB FK to auth.users — trusted from the verified JWT, same as
    # `user_id` on every other non-auth table in the platform.
    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # RC-1 free-text niche label (e.g. "Salon"). Kept for back-compat; RC-2
    # adds the structured `niche_id` below and new work should use that.
    niche: Mapped[str | None] = mapped_column(String(120), nullable=True)
    # RC-2: the catalog niche this business belongs to. Nullable — a
    # business set up under RC-1 has none until the owner picks one, and the
    # questionnaire flow simply offers no services until they do.
    niche_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("niches.id", ondelete="SET NULL"), nullable=True
    )

    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")

    # Owner-managed branding assets (public collector landing screen). Both
    # nullable — a business has neither until the owner uploads one. Every
    # value here is a full public URL through the `/business-images/` Nginx
    # proxy (see `BusinessImageStorage`), never a raw MinIO URL, and every
    # upload mints a brand-new immutable object key — these columns are
    # never pointed at an object that gets overwritten in place.
    logo_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    welcome_image_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)

    __table_args__ = (Index("ix_review_businesses_user_id", "user_id"),)
