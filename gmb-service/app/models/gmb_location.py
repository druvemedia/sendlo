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

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, Index, String
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import ReviewSyncStatus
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
    # to directly. GMB-1: Google's Business Information API v1 itself
    # returns a location's bare `name` as just "locations/{id}" (no
    # account prefix, verified against Google's current docs) — this
    # column is deliberately always stored FULLY QUALIFIED regardless
    # (see `location_service._qualified_location_resource`), because the
    # legacy v4 Reviews API `review_sync_service.py` calls (Phase 2) needs
    # the full path.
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
    # Metadata sync (discovery: display_name/address/is_verified) — kept
    # deliberately separate from the review-sync fields below, same
    # reasoning instagram-service gives for keeping token refresh and
    # profile refresh on independent cadences: conflating the two would
    # mean review-sync timing depends on whatever schedule location-
    # metadata refresh happens to run on.
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # --- Review sync (Phase 2) ---
    last_review_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When this location is next due for a review-sync pass. NULL means
    # "due immediately" (never synced, or a manual sync was requested via
    # `POST /gmb/locations/{id}/sync` — see that endpoint). Jitter is
    # folded into this value each time it's recomputed (see
    # `review_sync_service.py`), not applied separately at read time, so
    # staggering survives a worker restart instead of every due location
    # firing simultaneously the moment the worker comes back up.
    next_review_sync_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    review_sync_status: Mapped[ReviewSyncStatus] = mapped_column(
        Enum(
            ReviewSyncStatus,
            name="review_sync_status_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        default=ReviewSyncStatus.PENDING,
        server_default=ReviewSyncStatus.PENDING.value,
        nullable=False,
    )
    last_review_sync_error: Mapped[str | None] = mapped_column(String(1000), nullable=True)

    __table_args__ = (
        Index(
            "ix_gmb_locations_account_resource",
            "gmb_account_id",
            "google_location_resource",
            unique=True,
        ),
    )
