"""Schemas for business context — shared by the console
(`/api/v1/review/businesses/{id}/context`) and the admin-service-proxied
`/api/v1/internal/review/businesses/{id}/context` route.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.models.enums import ContextSource


class BusinessContextContent(BaseModel):
    """The editable context fields. Every field is optional — a sparse
    context is valid, the generator just has less to work with."""

    model_config = {"extra": "forbid"}

    brand_tone: str | None = Field(default=None, max_length=255)
    language: str | None = Field(default=None, max_length=16)
    preferred_terminology: dict | None = None
    services: list[str] | None = None
    products: list[str] | None = None
    areas_served: list[str] | None = None
    emphasize: list[str] | None = None
    avoid: list[str] | None = None
    seo_keywords: list[str] | None = None
    review_writing_preferences: str | None = Field(default=None, max_length=8000)
    additional_instructions: str | None = Field(default=None, max_length=8000)


class BusinessContextVersionResponse(BaseModel):
    id: UUID
    business_id: UUID
    source: ContextSource
    version: int
    is_active: bool
    brand_tone: str | None
    language: str
    preferred_terminology: dict | None
    services: list | None
    products: list | None
    areas_served: list[str] | None
    emphasize: list[str] | None
    avoid: list[str] | None
    seo_keywords: list[str] | None
    review_writing_preferences: str | None
    additional_instructions: str | None
    created_by_user_id: UUID | None
    created_by_admin_id: str | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class BusinessContextResponse(BaseModel):
    """Everything the console needs: the full version history plus the
    currently-active version of each provenance layer."""

    versions: list[BusinessContextVersionResponse]
    active_owner: BusinessContextVersionResponse | None
    active_super_admin: BusinessContextVersionResponse | None
