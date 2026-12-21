"""Business logic for `Campaign` CRUD + activation.

Ownership chain on every authenticated call: campaign -> location ->
business (`user_id`-scoped). The public collector flow does NOT go through
this service (see `CollectorService`).

GAP-7: `Campaign.settings` (JSONB) is a genuinely opaque, unvalidated free
dict — see the model's own docstring ("Reserved for later phases; a
validated shape is not enforced") and
docs/BACKEND_REVIEW_COLLECTOR_GAP6_GAP7_CHECKPOINT.md. Nothing here
interprets its keys; the only guard is a serialized-size cap (matching
`_clean_text`'s own settings-driven-limit style elsewhere in this
codebase), so an unbounded payload can't be written through the console.
Unknown/arbitrary keys are otherwise preserved exactly as submitted —
callers may already depend on round-tripping a dict shape this service
never validates.
"""

import json
import uuid

from app.core.config import Settings
from app.models.campaign import Campaign
from app.models.enums import CampaignType
from app.repositories.business_repository import BusinessRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.location_repository import LocationRepository
from app.services.tokens import new_public_token
from sendlo_shared.exceptions import NotFoundException, ValidationException


class CampaignService:
    def __init__(
        self,
        *,
        settings: Settings,
        business_repo: BusinessRepository,
        location_repo: LocationRepository,
        campaign_repo: CampaignRepository,
    ) -> None:
        self._settings = settings
        self._businesses = business_repo
        self._locations = location_repo
        self._campaigns = campaign_repo

    # ------------------------------------------------------------------
    # Ownership helpers
    # ------------------------------------------------------------------
    async def _owned_location(self, *, user_id: uuid.UUID, location_id: uuid.UUID):
        location = await self._locations.get_by_id(location_id)
        if location is None:
            raise NotFoundException("Location not found")
        if await self._businesses.get_owned(user_id=user_id, business_id=location.business_id) is None:
            raise NotFoundException("Location not found")
        return location

    async def _owned_campaign(self, *, user_id: uuid.UUID, campaign_id: uuid.UUID) -> Campaign:
        campaign = await self._campaigns.get_by_id(campaign_id)
        if campaign is None:
            raise NotFoundException("Campaign not found")
        await self._owned_location(user_id=user_id, location_id=campaign.location_id)
        return campaign

    # ------------------------------------------------------------------
    # Presentation helpers
    # ------------------------------------------------------------------
    def public_review_url(self, campaign: Campaign) -> str:
        base = self._settings.public_base_url.rstrip("/")
        return f"{base}/r/{campaign.public_token}"

    def qr_url(self, campaign: Campaign) -> str:
        """Task 16: what a QR code contains. The same address with a marker, so scans can be told apart from opened
        links. QR codes made before this contain the plain address and keep working."""
        return f"{self.public_review_url(campaign)}?s=qr"

    async def effective_google_review_url(self, campaign: Campaign) -> str | None:
        if campaign.google_review_url:
            return campaign.google_review_url
        location = await self._locations.get_by_id(campaign.location_id)
        return location.google_review_url if location else None

    # ------------------------------------------------------------------
    # GAP-7: opaque-settings size guard (no shape/key validation)
    # ------------------------------------------------------------------
    def _check_settings_size(self, settings: dict | None) -> None:
        if not settings:
            return
        size = len(json.dumps(settings))
        limit = self._settings.campaign_settings_max_bytes
        if size > limit:
            raise ValidationException(f"settings exceeds the {limit}-byte limit")

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------
    async def create(
        self,
        *,
        user_id: uuid.UUID,
        location_id: uuid.UUID,
        name: str,
        campaign_type: CampaignType = CampaignType.OTHER,
        google_review_url: str | None = None,
        settings: dict | None = None,
    ) -> Campaign:
        await self._owned_location(user_id=user_id, location_id=location_id)
        self._check_settings_size(settings)
        return await self._campaigns.create(
            location_id=location_id,
            name=name,
            campaign_type=campaign_type,
            google_review_url=google_review_url,
            token_factory=new_public_token,
            settings=settings,
        )

    async def list(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> list[Campaign]:
        await self._owned_location(user_id=user_id, location_id=location_id)
        return await self._campaigns.list_for_location(location_id)

    async def get(self, *, user_id: uuid.UUID, campaign_id: uuid.UUID) -> Campaign:
        return await self._owned_campaign(user_id=user_id, campaign_id=campaign_id)

    async def update(self, *, user_id: uuid.UUID, campaign_id: uuid.UUID, fields: dict) -> Campaign:
        campaign = await self._owned_campaign(user_id=user_id, campaign_id=campaign_id)
        if fields.get("settings") is not None:
            self._check_settings_size(fields["settings"])
        for key in ("name", "campaign_type", "google_review_url", "settings", "is_active"):
            if key in fields and fields[key] is not None:
                setattr(campaign, key, fields[key])
        return campaign

    async def set_active(self, *, user_id: uuid.UUID, campaign_id: uuid.UUID, is_active: bool) -> Campaign:
        campaign = await self._owned_campaign(user_id=user_id, campaign_id=campaign_id)
        campaign.is_active = is_active
        return campaign

    async def delete(self, *, user_id: uuid.UUID, campaign_id: uuid.UUID) -> None:
        campaign = await self._owned_campaign(user_id=user_id, campaign_id=campaign_id)
        await self._campaigns.delete(campaign)
