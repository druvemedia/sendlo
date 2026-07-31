"""Request/response schemas for `/accounts/{id}/media*` and `/media/{id}`."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel


class CreatorMediaResponse(BaseModel):
    id: UUID
    instagram_account_id: UUID
    platform: str
    platform_media_id: str
    caption: str | None
    media_type: str | None
    media_product_type: str | None
    media_url: str | None
    thumbnail_url: str | None
    permalink: str | None
    posted_at: datetime | None
    like_count: int | None
    comments_count: int | None
    created_at: datetime

    model_config = {"from_attributes": True}


class MediaListResponse(BaseModel):
    items: list[CreatorMediaResponse]
    total: int


class MediaSyncResponse(BaseModel):
    synced_count: int
    items: list[CreatorMediaResponse]
