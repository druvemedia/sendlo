"""GMB-11G: the `gmb.gmb_owner_services` table — services/offerings the business
OWNER says this location provides, entered in Sendlo.

Deliberately separate from `GmbLocation.service_items` (Google's snapshot):
that column is Google Business Profile API Content — fully replaced by every
profile sync and cleared by the 30-day Content-retention sweep
(`GmbLocationRepository._CONTENT_FIELDS`). Owner services are Sendlo-owned
data, so neither touches them. They are never written back to Google.

Topic selection merges both pools in memory (`post_topic_selection.
merged_service_candidates`): an owner service is a grounded business fact
exactly like a Google one. Identity is the normalised name, compared
case-insensitively (unique `(gmb_location_id, lower(name))`); rotation history
lives on generation attempts, so no last-used/key/source/order columns exist.
"""

from __future__ import annotations

import uuid

from sqlalchemy import Boolean, ForeignKey, Index, String, func
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin

OWNER_SERVICE_NAME_MAX_LENGTH = 255
OWNER_SERVICE_DESCRIPTION_MAX_LENGTH = 300


class GmbOwnerService(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "gmb_owner_services"

    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.gmb_locations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(OWNER_SERVICE_NAME_MAX_LENGTH), nullable=False)
    description: Mapped[str | None] = mapped_column(String(OWNER_SERVICE_DESCRIPTION_MAX_LENGTH), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        Index("uq_gmb_owner_services_location_lower_name", "gmb_location_id", func.lower(name), unique=True),
    )
