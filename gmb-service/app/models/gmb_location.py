"""The `gmb.gmb_locations` table: a discovered Google Business Profile
location under a connected `GmbAccount`, and whether the business has
turned automation on for it.

Discovery (`GET /gmb/accounts/{id}/locations`) upserts one row per location
the connected Google identity can see, all `enabled=false`; the business
then opts a specific location in via `POST /gmb/locations/{id}/enable`.
Nothing in review-sync/AI-generation (Phase 2+) acts on a location that
isn't both `enabled` and `is_verified` — see the approved architecture's
failure matrix for the unverified-location case.

--- Google Business Profile API Content retention (GMB-2 compliance fix) ---
Google's Business Profile APIs policy (developers.google.com/my-business/
content/policies, "Content storage") states, verbatim: "You cannot
pre-fetch, cache, index, or store any content provided through the
Business Profile APIs ('Content') for use outside of your Business
Profile project except for limited amounts of Content. You can store
limited amounts of Content only to improve the performance of your
project." Stored Content "must be stored temporarily for no more than
30 calendar days," "stored securely," and "cannot be manipulated or
aggregated in any way." No exemption for identifiers is stated anywhere
in that policy, the Terms of Service, or the FAQ — same conclusion this
codebase's own prior compliance review already reached for
`gmb_reviews` (see `GmbReview`'s module docstring).

LOCKED PRODUCT DECISION for this table: BOTH of the following are
treated as temporary Business Profile API Content, capped at
`Settings.gmb_profile_content_retention_days` (default/max 30 days) via
the single shared `google_content_expires_at` column below:
  - PROFILE fields: `display_name`, `address`, `is_verified`,
    `phone_number`, `website_uri`, `primary_category_name`,
    `regular_hours`, `business_status`, `place_id`.
  - RESOURCE IDENTIFIERS: `google_account_resource`,
    `google_location_resource` — deliberately NOT exempted, even though
    they are structurally useful, because they too are literally
    "content provided through the Business Profile APIs" (returned by
    `accounts.list`/`accounts.locations.list`) with no textual carve-out.

NOT Content, and therefore NOT subject to this expiry (kept indefinitely):
  - `enabled` — Sendlo's own selection decision, never returned by Google.
  - `last_synced_at`, `last_profile_synced_at`, `profile_sync_status`,
    `profile_sync_error`, and every review-sync bookkeeping field below —
    all Sendlo-generated, never returned by Google.
  - `GmbAccount`'s `google_user_id`/`email`/`scope`/`access_token`/
    `refresh_token` — these come from Google's OAuth/OpenID Connect
    endpoints (`oauth2.googleapis.com`/`accounts.google.com`/
    `openidconnect.googleapis.com`), NOT from one of the three Business
    Profile APIs this policy is scoped to. A DIFFERENT policy domain
    (Google's general OAuth 2.0 API terms) governs those, and explicitly
    contemplates long-lived refresh-token storage for ongoing authorized
    access — see `GmbAccount`'s own docstring. The OAuth connection is
    therefore NEVER affected by this table's Content expiry.
  - `gmb_business_context` — 100% admin-authored, never Google-derived;
    untouched by this mechanism entirely (see that model's own docstring).

EXPIRY BEHAVIOR: `GmbLocationRepository._apply_content_expiry` clears
every Content column above to NULL (never partial — same "whole thing
or nothing" reasoning `gmb_reviews`' retention already established,
since retaining even one Content field under a different name would
still violate the policy) and sets `profile_sync_status = EXPIRED` once
`google_content_expires_at <= now`. This runs BOTH opportunistically (any
read of a location applies it inline, so an API response can never present
expired Content as current — see `location_service.py`) and via a
periodic sweep (`app/workers/profile_retention_worker.py`) for rows
nobody happens to read again before/after expiry. `google_content_expires_at`
itself is set to NULL once cleared (not left in the past) — the mechanism
is idempotent: re-running it against an already-cleared row is a no-op.

CONSEQUENCE FOR RE-DISCOVERY (deliberate, not a bug): once
`google_account_resource`/`google_location_resource` are cleared, this
row can no longer be matched against a fresh `accounts.locations.list`
response (the whole point of clearing them). `LocationService
.discover_locations` (unchanged) remains the correct rediscovery
primitive — it re-runs the OAuth-authorized Google call and upserts
whatever it finds — but it cannot know that a NEW row it creates
"is really" this OLD, now-identifier-less row; no safe matching signal
survives expiry (title/address/place_id are Content too, cleared at the
same time). Per the approved design: this requires the business owner
to explicitly re-select/re-enable the location again, rather than the
system guessing. The old row is never deleted (id/`gmb_account_id`/
`enabled`/any `GmbBusinessContext`/`GmbAutomationSettings` attached to
it survive), it simply becomes an identifier-less shell until either a
fresh `enable_location` (via a newly-discovered row) supersedes it in
the business owner's UI, or a future phase adds an explicit merge flow.

GMB-3 INTEGRATION REQUIREMENT (documented, not implemented here): a
location whose `google_location_resource` is NULL must not be handed to
`review_sync_service.py`'s Reviews API calls (it would build a broken
URL). This phase's mitigation, entirely on the GMB-2 side, is that
`_apply_content_expiry` also pushes `next_review_sync_at` far into the
future when clearing a location — using review-sync's EXISTING
scheduling field, not new code in `review_sync_service.py`/
`review_sync_worker.py` — so the existing (unmodified) due-query simply
stops selecting it until a future phase re-syncs and repopulates a
valid identifier. GMB-3 itself must still be taught to tolerate/rediscover
a NULL identifier if a location can become due again before that
happens; not solved here, per this phase's explicit scope boundary.
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, Float, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import GmbProfileSyncStatus, ReviewSyncStatus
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
    #
    # GMB-2 compliance fix: NULLABLE (was NOT NULL) — this is Business
    # Profile API Content per the locked policy decision above, and is
    # cleared to NULL once `google_content_expires_at` passes. See the
    # module docstring's "Google Business Profile API Content retention"
    # section for the full reasoning and the re-discovery consequence.
    google_account_resource: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Full resource name, e.g. "accounts/12345/locations/67890" — what
    # every subsequent Business Information/Reviews API call is addressed
    # to directly, WHILE NOT EXPIRED. GMB-1: Google's Business Information
    # API v1 itself returns a location's bare `name` as just
    # "locations/{id}" (no account prefix, verified against Google's
    # current docs) — this column is deliberately always stored FULLY
    # QUALIFIED when present (see `location_service._qualified_location_resource`),
    # because the legacy v4 Reviews API `review_sync_service.py` calls
    # (Phase 2) needs the full path.
    #
    # GMB-2 compliance fix: NULLABLE (was NOT NULL) — same reasoning as
    # `google_account_resource` above. The unique index below still holds
    # once multiple locations under one account are NULL simultaneously
    # (Postgres treats each NULL as distinct for uniqueness purposes).
    google_location_resource: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # GMB-2 compliance fix: when the last successful discovery/profile
    # sync's Content is due to expire — governs EVERY Content column in
    # this section (profile fields AND the two resource identifiers
    # above), per the locked "one shared timestamp, not one per field"
    # decision. NULL means "nothing currently cached" (never synced, or
    # already cleared by expiry) — there is nothing to expire.
    # GMB-RETENTION-1: set on every successful discovery upsert or profile
    # sync to the EARLIEST fetch time of the Content the row still holds
    # (`min(last_synced_at, last_profile_synced_at)`) + retention, so a
    # partial refresh never extends older Content; NEVER extended by a
    # failed attempt (see `GmbLocationRepository`). The review-sync worker
    # re-runs discovery and the profile sync weekly to keep both fresh.
    google_content_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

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
    # Task 16: Google's own review count and average rating, read with every review sync. The sync stops at
    # `gmb_review_sync_max_pages`, so counting `gmb_reviews` rows is wrong for a location with more reviews than that.
    # Google Content: cleared with the rest on expiry, and by its own age if only discovery kept the row fresh.
    google_review_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    google_review_average: Mapped[float | None] = mapped_column(Float, nullable=True)
    google_review_totals_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # --- Google profile sync (GMB-2) ---
    # GOOGLE-OWNED fields, populated by `locations.get` at enable-time (see
    # `location_service.py`). Deliberately separate from `gmb_business_context`
    # (admin-owned, AI-grounding input) — see that model's own docstring;
    # GMB-2 never writes here. All nullable: a discovered-but-not-yet-enabled
    # location has none of these, and a failed sync attempt leaves whatever
    # was last successfully fetched untouched rather than clearing it.
    phone_number: Mapped[str | None] = mapped_column(String(64), nullable=True)
    website_uri: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    # Google's `categories.primaryCategory.displayName` only — Sendlo does
    # not currently need `additionalCategories` or the category's stable
    # `name` id, so they are deliberately not persisted (smallest correct
    # design; add if a real product need for them appears).
    primary_category_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Google's `regularHours.periods` array, stored verbatim (structured
    # JSON, not flattened) — hours are inherently structured data and
    # flattening them into a display string now would be lossy for
    # whatever future feature needs day/time granularity.
    regular_hours: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # Google's `openInfo.status` RAW enum value (e.g. "OPEN",
    # "CLOSED_PERMANENTLY", "CLOSED_TEMPORARILY") — a plain string, NOT a
    # Postgres native enum, same reasoning as `GmbReview.reply_state`:
    # this is Google's own enum, which can grow: a plain string never
    # requires a migration to accept a new value Google introduces. NULL
    # means "never synced" or "Google didn't report a status" — never
    # coerced into "CLOSED".
    business_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Google's `metadata.placeId` — only ever set when Google actually
    # returns one for this location.
    place_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # GMB-10B-1: Google's `serviceItems`, one row per location — the
    # services actually configured on THIS Google Business Profile
    # location (never a cross-service or account-global list). Stored as
    # JSONB, same structured-data precedent as `regular_hours` above, but
    # NORMALIZED rather than verbatim: unlike `regular_hours`, this is not
    # a straight passthrough of Google's response shape. Each list entry
    # is one of:
    #   {"kind": "structured", "service_type_id": str, "display_name":
    #    str | None, "resolved": bool, "description": str | None}
    #   {"kind": "free_form", "category": str, "display_name": str,
    #    "description": str | None, "language_code": str | None}
    # `display_name` for a structured item is resolved via a bounded
    # `categories.batchGet` call (see `location_service.py`); when
    # resolution is unavailable or the id is unknown, `resolved` is False
    # and `display_name` is None — never a fabricated name. `price` is
    # deliberately NOT persisted (no current consumer needs it; see
    # GMB-10B-1 audit). NULL means "never synced since this field was
    # added" (existing locations remain NULL until their next enable/
    # refresh); `[]` means "synced, Google reported no services."
    service_items: Mapped[list | None] = mapped_column(JSONB, nullable=True)

    # Last time a profile sync attempt SUCCEEDED (never updated on
    # failure — a failed attempt must not make stale-but-valid data look
    # freshly synced). `profile_sync_status`/`profile_sync_error` reflect
    # the MOST RECENT attempt's outcome, success or failure, independent
    # of this timestamp.
    last_profile_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    profile_sync_status: Mapped[GmbProfileSyncStatus] = mapped_column(
        Enum(
            GmbProfileSyncStatus,
            name="gmb_profile_sync_status_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        default=GmbProfileSyncStatus.PENDING,
        server_default=GmbProfileSyncStatus.PENDING.value,
        nullable=False,
    )
    profile_sync_error: Mapped[str | None] = mapped_column(String(1000), nullable=True)

    __table_args__ = (
        Index(
            "ix_gmb_locations_account_resource",
            "gmb_account_id",
            "google_location_resource",
            unique=True,
        ),
    )
