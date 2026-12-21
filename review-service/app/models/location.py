"""The `review.locations` table: one physical/branch location of a business.

A campaign belongs to a location; a location carries the default Google
review URL that a campaign can override. `google_review_url` is provided by
the owner or a super admin — RC-1 has no Google API, no OAuth, no GMB
lookup.
"""

import uuid

from sqlalchemy import Boolean, ForeignKey, Index, String
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class Location(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One location under a `Business`."""

    __tablename__ = "locations"

    business_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("businesses.id", ondelete="CASCADE"),
        nullable=False,
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    address: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    area_served: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Default handoff URL for campaigns under this location. Plain text,
    # owner/admin supplied — never derived from a Google API in RC-1.
    google_review_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)

    # Task 16: the Google Business Profile location (`gmb.gmb_locations.id`) the owner says this is. Set only through
    # `PUT /review/locations/{id}/google-location`, which asks gmb-service whether the location is theirs. No foreign
    # key: it belongs to another service, so the row can go away or change hands. It is only a label for putting
    # results side by side and gives access to nothing; gmb-service checks the owner on every read of its own.
    gmb_location_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)

    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (Index("ix_review_locations_business_id", "business_id"),)
