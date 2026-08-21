"""The `gmb.gmb_locations` table: a discovered Google Business Profile
location under a connected `GmbAccount`, and whether the business has
turned automation on for it.

Discovery (`GET /gmb/accounts/{id}/locations`) upserts one row per location
the connected Google identity can see, all `enabled=false`; the business
then opts a specific location in via `POST /gmb/locations/{id}/enable`.
Nothing in review-sync/AI-generation (Phase 2+) acts on a location that
isn't both `enabled` and `is_verified` — see the approved architecture's
failure matrix for the unverified-location case.
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, String
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class GmbLocation(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A Business Profile location reachable via a connected `GmbAccount`."""

    __tablename__ = "gmb_locations"

    gmb_account_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{Base.metadata.schema}.gmb_accounts.id"), nullable=False, index=True
    )

    # The parent Business Profile "account" resource this location was
    # discovered under (e.g. "accounts/12345") — a single Google identity
    # can see locations across more than one such account. Kept alongside
    # the location's own resource name so review-sync (Phase 2) never has
    # to re-derive it.
    google_account_resource: Mapped[str] = mapped_column(String(255), nullable=False)
    # Full resource name, e.g. "accounts/12345/locations/67890" — what
    # every subsequent Business Information/Reviews API call is addressed
    # to directly.
    google_location_resource: Mapped[str] = mapped_column(String(255), nullable=False)

    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    address: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    # Nullable, not a default-False boolean: Business Information API
    # verification-state detection is best-effort in this phase (see
    # `GoogleBusinessProfileClient.list_locations`'s docstring) — NULL
    # means "not yet determined," not "confirmed unverified." Automation
    # eligibility (Phase 2+) must treat NULL the same as False, never as True.
    is_verified: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index(
            "ix_gmb_locations_account_resource",
            "gmb_account_id",
            "google_location_resource",
            unique=True,
        ),
    )
