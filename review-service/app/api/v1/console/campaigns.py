"""`/api/v1/review/...` — creator-JWT CRUD for campaigns under a location,
plus on-demand QR rendering of a campaign's public review URL."""

import uuid

from fastapi import APIRouter, Depends, Query, Response

from app.api.deps import get_campaign_service, get_current_user_id, get_unrestricted_user_id
from app.models.campaign import Campaign
from app.schemas.campaign import CampaignCreateRequest, CampaignResponse, CampaignUpdateRequest
from app.services.campaign_service import CampaignService
from app.services.qr_service import render_qr
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/review")


async def _dump(service: CampaignService, campaign: Campaign) -> dict:
    return CampaignResponse(
        id=campaign.id,
        location_id=campaign.location_id,
        name=campaign.name,
        campaign_type=campaign.campaign_type,
        public_token=campaign.public_token,
        public_review_url=service.public_review_url(campaign),
        google_review_url=campaign.google_review_url,
        effective_google_review_url=await service.effective_google_review_url(campaign),
        is_active=campaign.is_active,
        settings=campaign.settings,
        created_at=campaign.created_at,
        updated_at=campaign.updated_at,
    ).model_dump(mode="json")


@router.post("/locations/{location_id}/campaigns")
async def create_campaign(
    location_id: uuid.UUID,
    payload: CampaignCreateRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: CampaignService = Depends(get_campaign_service),
) -> dict:
    campaign = await service.create(
        user_id=user_id,
        location_id=location_id,
        name=payload.name,
        campaign_type=payload.campaign_type,
        google_review_url=payload.google_review_url,
        settings=payload.settings,
    )
    return success_response(data=await _dump(service, campaign), message="Campaign created")


@router.get("/locations/{location_id}/campaigns")
async def list_campaigns(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: CampaignService = Depends(get_campaign_service),
) -> dict:
    campaigns = await service.list(user_id=user_id, location_id=location_id)
    return success_response(data=[await _dump(service, c) for c in campaigns])


@router.get("/campaigns/{campaign_id}")
async def get_campaign(
    campaign_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: CampaignService = Depends(get_campaign_service),
) -> dict:
    campaign = await service.get(user_id=user_id, campaign_id=campaign_id)
    return success_response(data=await _dump(service, campaign))


@router.patch("/campaigns/{campaign_id}")
async def update_campaign(
    campaign_id: uuid.UUID,
    payload: CampaignUpdateRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: CampaignService = Depends(get_campaign_service),
) -> dict:
    campaign = await service.update(
        user_id=user_id, campaign_id=campaign_id, fields=payload.model_dump(exclude_unset=True)
    )
    return success_response(data=await _dump(service, campaign), message="Campaign updated")


@router.post("/campaigns/{campaign_id}/activate")
async def activate_campaign(
    campaign_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: CampaignService = Depends(get_campaign_service),
) -> dict:
    campaign = await service.set_active(user_id=user_id, campaign_id=campaign_id, is_active=True)
    return success_response(data=await _dump(service, campaign), message="Campaign activated")


@router.post("/campaigns/{campaign_id}/deactivate")
async def deactivate_campaign(
    campaign_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: CampaignService = Depends(get_campaign_service),
) -> dict:
    campaign = await service.set_active(user_id=user_id, campaign_id=campaign_id, is_active=False)
    return success_response(data=await _dump(service, campaign), message="Campaign deactivated")


@router.delete("/campaigns/{campaign_id}")
async def delete_campaign(
    campaign_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: CampaignService = Depends(get_campaign_service),
) -> dict:
    await service.delete(user_id=user_id, campaign_id=campaign_id)
    return success_response(message="Campaign deleted")


@router.get("/campaigns/{campaign_id}/qr")
async def get_campaign_qr(
    campaign_id: uuid.UUID,
    fmt: str = Query(default="png", alias="format", pattern="^(png|svg)$"),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: CampaignService = Depends(get_campaign_service),
) -> Response:
    """Returns the QR image (PNG or SVG) encoding the campaign's public
    review URL with the `?s=qr` marker (Task 16). A raw image body, not the JSON envelope — same escape hatch
    webhook-service uses for its non-JSON external contract. Nothing is
    stored: the QR is rendered fresh from the URL on every call."""
    campaign = await service.get(user_id=user_id, campaign_id=campaign_id)
    body, media_type = render_qr(service.qr_url(campaign), fmt=fmt)
    return Response(content=body, media_type=media_type)
