"""Request/response shapes for `/internal/campaigns/*` (plan §5/H2, Gate 7).
Consumed exclusively by admin-service, which has already resolved the
audience by the time it calls `POST /internal/campaigns` — see
`NotificationCampaignService`'s module docstring for why audience
resolution isn't this service's job.
"""

import uuid
from datetime import datetime

from pydantic import BaseModel


class CreateCampaignRequest(BaseModel):
    name: str
    created_by: uuid.UUID
    channels: list[str]
    segment_filter: dict = {}
    resolved_recipient_ids: list[uuid.UUID]
    audience_estimate: int
    idempotency_key: str
    notification_key: str | None = None
    ad_hoc_content: dict | None = None
    preference_tier: str | None = None
    scheduled_for: datetime | None = None


class NotificationCampaignResponse(BaseModel):
    id: uuid.UUID
    name: str
    created_by: uuid.UUID
    notification_key: str | None
    ad_hoc_content: dict | None
    segment_filter: dict
    channels: list
    status: str
    scheduled_for: datetime | None
    audience_estimate: int | None
    cancelled_at: datetime | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class CampaignStatusCountsResponse(BaseModel):
    campaign: NotificationCampaignResponse
    status_counts: dict[str, int]
