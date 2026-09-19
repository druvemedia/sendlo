"""Request/response schemas for `/gmb/accounts/{id}/locations` and
`/gmb/locations/{id}/*`.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from app.models.enums import GmbProfileSyncStatus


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

    model_config = {"from_attributes": True}
