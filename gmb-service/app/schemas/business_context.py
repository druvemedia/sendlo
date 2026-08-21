"""Request/response schemas for `GET/PUT /gmb/locations/{id}/context`.

Every field is optional on the request — an admin fills this in
incrementally, and a PUT with a partial body should not wipe out fields
that already have a value (see `BusinessContextUpsertRequest`'s `exclude_unset`
handling in `app/api/v1/business_context.py`).
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel


class BusinessContextUpsertRequest(BaseModel):
    model_config = {"extra": "forbid"}

    business_name: str | None = None
    category: str | None = None
    description: str | None = None
    brand_tone: str | None = None
    language: str | None = None
    brand_instructions: str | None = None
    forbidden_topics: list[str] | None = None
    preferred_phrases: list[str] | None = None
    sign_off: str | None = None
    escalation_contact: str | None = None


class BusinessContextResponse(BaseModel):
    gmb_location_id: UUID
    business_name: str | None
    category: str | None
    description: str | None
    brand_tone: str | None
    language: str
    brand_instructions: str | None
    forbidden_topics: list[str] | None
    preferred_phrases: list[str] | None
    sign_off: str | None
    escalation_contact: str | None
    created_by_admin_id: UUID | None
    updated_at: datetime

    model_config = {"from_attributes": True}
