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

from sqlalchemy import ARRAY, DateTime, Float, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin

# The persisted language default, and the column widths below, are named so the request schema
# (`app/schemas/business_context.py`) and the repository share ONE definition with the table instead of
# repeating literals. The VALUES are exactly what migration 0081fdd5e141 created — this is not a schema change.
DEFAULT_LANGUAGE = "en"
SHORT_TEXT_MAX_LENGTH = 255  # business_name, category, brand_tone, sign_off, escalation_contact, list elements
LANGUAGE_MAX_LENGTH = 16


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

    business_name: Mapped[str | None] = mapped_column(String(SHORT_TEXT_MAX_LENGTH), nullable=True)
    category: Mapped[str | None] = mapped_column(String(SHORT_TEXT_MAX_LENGTH), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    brand_tone: Mapped[str | None] = mapped_column(String(SHORT_TEXT_MAX_LENGTH), nullable=True)
    # NOT NULL, always: a client "clearing" the language resets it to `DEFAULT_LANGUAGE` (see
    # `BusinessContextRepository.upsert`) — NULL is never stored.
    language: Mapped[str] = mapped_column(
        String(LANGUAGE_MAX_LENGTH), default=DEFAULT_LANGUAGE, server_default=DEFAULT_LANGUAGE
    )
    brand_instructions: Mapped[str | None] = mapped_column(Text, nullable=True)
    forbidden_topics: Mapped[list[str] | None] = mapped_column(ARRAY(String(SHORT_TEXT_MAX_LENGTH)), nullable=True)
    preferred_phrases: Mapped[list[str] | None] = mapped_column(ARRAY(String(SHORT_TEXT_MAX_LENGTH)), nullable=True)
    sign_off: Mapped[str | None] = mapped_column(String(SHORT_TEXT_MAX_LENGTH), nullable=True)
    escalation_contact: Mapped[str | None] = mapped_column(String(SHORT_TEXT_MAX_LENGTH), nullable=True)
    # GMB-10D: object key (inside the GMB post-images bucket's logo prefix)
    # of this location's VERIFIED brand logo, used only to composite the logo
    # onto generated thumbnails. Admin-managed like every column here; NO
    # write path exists yet (no API sets it) and it is never exposed in any
    # response schema. `NULL` (the only value today) means "no verified logo"
    # — thumbnails are then generated without one; a logo is never invented.
    logo_object_key: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # GMB-12G-2: deterministic local processing of that logo (see
    # `app/services/image/logo_processing.py`). All nullable; `logo_processing_status
    # IS NULL` with a logo set means "not processed yet" (logos stored before
    # 12G-2) — derived lazily, once, on first image use. Internal only: never
    # in any response schema.
    #   - `logo_cutout_object_key`: the derived composite-ready RGBA PNG
    #     (`{location}/{uuid}.cutout.png`, same PRIVATE bucket), or NULL when
    #     the original itself is the usable logo.
    #   - `logo_processing_status`: TRANSPARENT_ORIGINAL | BACKGROUND_REMOVED |
    #     BACKGROUND_KEPT | FAILED.
    #   - `logo_luminance`: 0-255 alpha-weighted luma of the CONTENT pixels.
    #   - `logo_content_box`: trimmed content bounds + canvas size (JSON).
    logo_cutout_object_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    logo_processing_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    logo_luminance: Mapped[float | None] = mapped_column(Float, nullable=True)
    logo_content_box: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    # GMB-10F: the owner's default IANA timezone for this location (e.g.
    # "Asia/Kolkata"). Neither Sendlo nor Google's Business Information API
    # stores one, and it is never guessed from the address, a UTC offset or the
    # browser — only an explicit owner value. Sendlo-owned (not Google Content,
    # so never cleared by the retention sweep). Each schedule COPIES the zone it
    # was created under, so editing this never moves an existing schedule.
    time_zone: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # No FK to auth.users — same cross-schema convention as `user_id`
    # elsewhere; this is the admin-service admin user's id, not a creator's.
    created_by_admin_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
