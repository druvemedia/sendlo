"""`/api/v1/internal/campaigns` — admin-scoped manual-campaign CRUD (plan
§5/H2, Gate 7). Consumed exclusively by admin-service, which has already
resolved the audience before calling `POST /campaigns` — see
`NotificationCampaignService`'s module docstring.
"""

import uuid

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_admin_service_caller, get_notification_campaign_service
from app.models.enums import CampaignStatus, PreferenceTier
from app.schemas.notification_campaign import (
    CampaignStatusCountsResponse,
    CreateCampaignRequest,
    NotificationCampaignResponse,
)
from app.services.notification_campaign_service import NotificationCampaignService
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.responses import ResponseMetadata, success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()


@router.post("/campaigns")
async def create_campaign(
    payload: CreateCampaignRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationCampaignService = Depends(get_notification_campaign_service),
) -> dict:
    preference_tier = None
    if payload.preference_tier is not None:
        try:
            preference_tier = PreferenceTier(payload.preference_tier)
        except ValueError as exc:
            raise ValidationException(f"Invalid preference_tier {payload.preference_tier!r}") from exc

    campaign = await service.create_campaign(
        name=payload.name, created_by=payload.created_by, channels=payload.channels,
        segment_filter=payload.segment_filter, resolved_recipient_ids=payload.resolved_recipient_ids,
        audience_estimate=payload.audience_estimate, idempotency_key=payload.idempotency_key,
        notification_key=payload.notification_key, ad_hoc_content=payload.ad_hoc_content,
        preference_tier=preference_tier, scheduled_for=payload.scheduled_for,
    )
    return success_response(
        data=NotificationCampaignResponse.model_validate(campaign).model_dump(mode="json"), message="Campaign created"
    )


@router.get("/campaigns")
async def list_campaigns(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    status: str | None = Query(default=None),
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationCampaignService = Depends(get_notification_campaign_service),
) -> dict:
    status_filter = None
    if status:
        try:
            status_filter = CampaignStatus(status)
        except ValueError as exc:
            raise ValidationException(f"Invalid status {status!r}") from exc
    items, total = await service.list_campaigns(offset=(page - 1) * page_size, limit=page_size, status=status_filter)
    data = [NotificationCampaignResponse.model_validate(item).model_dump(mode="json") for item in items]
    return success_response(data=data, metadata=ResponseMetadata(page=page, page_size=page_size, total=total))


@router.get("/campaigns/{campaign_id}")
async def get_campaign(
    campaign_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationCampaignService = Depends(get_notification_campaign_service),
) -> dict:
    campaign = await service.get_campaign(campaign_id)
    status_counts = await service.get_campaign_status_counts(campaign_id)
    return success_response(
        data=CampaignStatusCountsResponse(
            campaign=NotificationCampaignResponse.model_validate(campaign), status_counts=status_counts
        ).model_dump(mode="json")
    )


@router.post("/campaigns/{campaign_id}/send")
async def send_campaign(
    campaign_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationCampaignService = Depends(get_notification_campaign_service),
) -> dict:
    """Commits a DRAFT campaign to SCHEDULED (if `scheduled_for` is set
    and in the future) or SENDING (immediate) — the confirmation-threshold
    gate for large audiences is admin-service's own route-level
    responsibility (it already knows `audience_estimate` before ever
    calling this), not re-implemented here."""
    campaign = await service.commit_to_send(campaign_id)
    return success_response(
        data=NotificationCampaignResponse.model_validate(campaign).model_dump(mode="json"), message="Campaign committed"
    )


@router.post("/campaigns/{campaign_id}/cancel")
async def cancel_campaign(
    campaign_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationCampaignService = Depends(get_notification_campaign_service),
) -> dict:
    campaign = await service.cancel_campaign(campaign_id)
    return success_response(
        data=NotificationCampaignResponse.model_validate(campaign).model_dump(mode="json"), message="Campaign cancelled"
    )
