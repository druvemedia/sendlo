"""Request/response schemas for `/gmb/accounts/{id}/locations` and
`/gmb/locations/{id}/*`.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from app.models.enums import GmbProfileSyncStatus, ReviewSyncStatus


class GmbLocationResponse(BaseModel):
    id: UUID
    gmb_account_id: UUID
    # GMB-2 compliance fix: nullable — this is Business Profile API Content
    # (see `GmbLocation`'s module docstring) and is cleared to NULL once its
    # retention window expires. Was `str` (non-nullable), which would have
    # raised a Pydantic validation error serializing any expired location.
    google_location_resource: str | None
    display_name: str | None
    address: str | None
    is_verified: bool | None
    enabled: bool
    last_synced_at: datetime | None
    created_at: datetime

    # --- GMB-2: Google profile data (locations.get, at enable-time) ---
    # Deliberately only these domain-approved fields — never the raw
    # Google response, never a token, never an internal Google resource
    # id beyond what was already exposed above.
    phone_number: str | None
    website_uri: str | None
    primary_category_name: str | None
    regular_hours: dict | None
    business_status: str | None
    place_id: str | None
    last_profile_synced_at: datetime | None
    profile_sync_status: GmbProfileSyncStatus
    profile_sync_error: str | None

    # --- GMB-3: review-sync status (already tracked on the model since
    # Phase 2; simply not previously surfaced over HTTP) — lets a dashboard
    # or the manual-sync caller see whether reviews are actually current
    # without a separate endpoint. `last_review_sync_error` is already a
    # sanitized message (see `review_sync_service.py`'s classified Google
    # exceptions / `google_client._safe_google_error_detail`), same
    # exposure precedent as `profile_sync_error` above — never a token,
    # never a raw Google response.
    review_sync_status: ReviewSyncStatus
    last_review_sync_at: datetime | None
    next_review_sync_at: datetime | None
    last_review_sync_error: str | None

    model_config = {"from_attributes": True}
