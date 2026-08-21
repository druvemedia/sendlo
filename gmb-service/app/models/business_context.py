"""The `gmb.gmb_business_context` table: admin-authoritative business
context for one location, used later (Phase 3+) as AI generation input.

Phase 1 constraint (explicit product decision): this is manually created
and maintained by an admin only. No website crawling, no automatic
extraction, no AI-driven discovery or mutation of this table — see the
approved architecture's Phase 1 scope note. Kept generically named
("business context," not "review-reply context") so a future GMB post-
automation feature can reuse the same row — see the approved architecture,
§31 (future compatibility).
"""

import uuid
from datetime import datetime

from sqlalchemy import ARRAY, DateTime, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class GmbBusinessContext(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Admin-managed business context for one `GmbLocation`. AI must never
    write to this table — see the approved architecture's security model.
    """

    __tablename__ = "gmb_business_context"

    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.gmb_locations.id"),
        nullable=False,
        unique=True,
    )

    business_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    category: Mapped[str | None] = mapped_column(String(255), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    brand_tone: Mapped[str | None] = mapped_column(String(255), nullable=True)
    language: Mapped[str] = mapped_column(String(16), default="en", server_default="en")
    brand_instructions: Mapped[str | None] = mapped_column(Text, nullable=True)
    forbidden_topics: Mapped[list[str] | None] = mapped_column(ARRAY(String(255)), nullable=True)
    preferred_phrases: Mapped[list[str] | None] = mapped_column(ARRAY(String(255)), nullable=True)
    sign_off: Mapped[str | None] = mapped_column(String(255), nullable=True)
    escalation_contact: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # No FK to auth.users — same cross-schema convention as `user_id`
    # elsewhere; this is the admin-service admin user's id, not a creator's.
    created_by_admin_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
