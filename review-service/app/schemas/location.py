"""Request/response schemas for `/api/v1/review/businesses/{id}/locations/*`."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


class LocationCreateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1, max_length=255)
    address: str | None = Field(default=None, max_length=1024)
    area_served: str | None = Field(default=None, max_length=255)
    google_review_url: str | None = Field(default=None, max_length=2048)


class LocationUpdateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    name: str | None = Field(default=None, min_length=1, max_length=255)
    address: str | None = Field(default=None, max_length=1024)
    area_served: str | None = Field(default=None, max_length=255)
    google_review_url: str | None = Field(default=None, max_length=2048)
    is_active: bool | None = None


class GoogleLocationLinkRequest(BaseModel):
    """Task 16: which Google Business Profile location this is; null removes the link."""

    model_config = {"extra": "forbid"}

    gmb_location_id: UUID | None


class LocationResponse(BaseModel):
    id: UUID
    business_id: UUID
    name: str
    address: str | None
    area_served: str | None
    google_review_url: str | None
    # Task 16: see `Location.gmb_location_id`.
    gmb_location_id: UUID | None = None
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
