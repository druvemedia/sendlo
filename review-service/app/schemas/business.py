"""Request/response schemas for `/api/v1/review/businesses/*`."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


class BusinessCreateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=8000)
    niche: str | None = Field(default=None, max_length=120)
    # RC-2: the structured catalog niche. Optional — a business can be
    # created now and pick a niche later.
    niche_id: UUID | None = None


class BusinessUpdateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=8000)
    niche: str | None = Field(default=None, max_length=120)
    niche_id: UUID | None = None
    is_active: bool | None = None


class BusinessResponse(BaseModel):
    id: UUID
    name: str
    description: str | None
    niche: str | None
    niche_id: UUID | None
    is_active: bool
    # Owner-managed branding (public collector landing screen). Uploaded via
    # the dedicated multipart endpoints below, never through this JSON
    # response — these fields are read-only here.
    logo_url: str | None
    welcome_image_url: str | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
