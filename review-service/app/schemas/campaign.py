"""Request/response schemas for `/api/v1/review/locations/{id}/campaigns/*`."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.models.enums import CampaignType


class CampaignCreateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1, max_length=255)
    campaign_type: CampaignType = CampaignType.OTHER
    google_review_url: str | None = Field(default=None, max_length=2048)
    settings: dict | None = None


class CampaignUpdateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    name: str | None = Field(default=None, min_length=1, max_length=255)
    campaign_type: CampaignType | None = None
    google_review_url: str | None = Field(default=None, max_length=2048)
    settings: dict | None = None
    is_active: bool | None = None


class CampaignResponse(BaseModel):
    id: UUID
    location_id: UUID
    name: str
    campaign_type: CampaignType
    public_token: str
    public_review_url: str
    google_review_url: str | None
    effective_google_review_url: str | None
    is_active: bool
    settings: dict
    created_at: datetime
    updated_at: datetime
