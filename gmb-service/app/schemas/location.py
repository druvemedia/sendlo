"""Request/response schemas for `/gmb/accounts/{id}/locations` and
`/gmb/locations/{id}/*`.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel


class GmbLocationResponse(BaseModel):
    id: UUID
    gmb_account_id: UUID
    google_location_resource: str
    display_name: str | None
    address: str | None
    is_verified: bool | None
    enabled: bool
    last_synced_at: datetime | None
    created_at: datetime

    model_config = {"from_attributes": True}
