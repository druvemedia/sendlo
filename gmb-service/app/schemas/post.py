"""Request/response schemas for AI-COMMON-4's post-generation endpoints.

`GmbPostGenerateRequest.post_type` is typed as `GmbPostType` so FastAPI/
Pydantic rejects an unknown post type with a 422 before the request ever
reaches the service (satisfies the "valid post type" validation
requirement structurally, not with hand-written code).

`GmbPostResponse` never carries `input_hash`, `input_snapshot`, or
`error_kind` — same principle as `GmbReplyResponse` (AI-COMMON-3):
informational fields only, never internal diagnostics.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.models.enums import GmbPostType


class GmbPostGenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    post_type: GmbPostType
    topic: str | None = None
    details: str | None = None
    cta_text: str | None = None
    offer_details: str | None = None
    event_details: str | None = None


class GmbPostResponse(BaseModel):
    id: UUID
    gmb_location_id: UUID
    post_type: GmbPostType
    title: str | None
    body: str | None
    cta_text: str | None
    provider: str | None
    model: str | None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)
