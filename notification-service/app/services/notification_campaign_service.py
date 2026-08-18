"""Manual Super Admin notification campaigns (plan §5/H2, Gate 7).

Audience resolution is deliberately NOT this service's job — admin-service
is the only service holding the cross-service credentials to query
payment-service/usage-service/instagram-service's audience-relevant data
(see the plan doc's Gate 7 status note for the audit that established
this), so it resolves `resolved_recipient_ids`/`audience_estimate` and
hands them to `create_campaign` already computed. This service's job is
everything downstream of "here is the frozen recipient list": template/
ad-hoc-content handling, idempotent creation, the DRAFT->SCHEDULED/SENDING
commit step, cancellation, and the worker-facing batch-fan-out methods.

`ad_hoc_content` campaigns are converted into a real, synthetic, published
template+version PER CHANNEL at creation time (composed via
`NotificationTemplateService`, not duplicated logic) — this is what lets
`RulesEngineService.dispatch_campaign_batch` look up "the campaign's
content" through the exact same `(notification_key, channel)` path a
rule-triggered delivery already uses, with zero special-casing in the
dispatch pipeline. The synthetic `notification_key` has no entry in
`NOTIFICATION_VARIABLE_ALLOWLIST`, so `create_version`'s existing variable
validation automatically rejects any `{{token}}` in ad-hoc content —
campaigns broadcast static content, never per-recipient personalization
(no per-user data is resolved for a campaign audience today).
"""

import uuid
from datetime import datetime, timezone

from app.models.enums import Channel, CampaignStatus, PreferenceTier, TemplateCategory
from app.models.notification_campaign import NotificationCampaign
from app.repositories.notification_campaign_repository import NotificationCampaignRepository
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_template_repository import NotificationTemplateRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository
from app.services.notification_template_service import NotificationTemplateService
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException
from sendlo_shared.logging import get_logger

logger = get_logger("notification-service.notification_campaign_service")

_VALID_CHANNELS = {c.value for c in Channel}


class NotificationCampaignService:
    def __init__(
        self,
        *,
        campaign_repo: NotificationCampaignRepository,
        delivery_repo: NotificationDeliveryRepository,
        template_service: NotificationTemplateService,
        template_repo: NotificationTemplateRepository,
        template_version_repo: NotificationTemplateVersionRepository,
    ) -> None:
        self._campaigns = campaign_repo
        self._deliveries = delivery_repo
        self._templates = template_service
        self._template_repo = template_repo
        self._template_versions = template_version_repo

    async def create_campaign(
        self,
        *,
        name: str,
        created_by: uuid.UUID,
        channels: list[str],
        segment_filter: dict,
        resolved_recipient_ids: list[uuid.UUID],
        audience_estimate: int,
        idempotency_key: str,
        notification_key: str | None = None,
        ad_hoc_content: dict | None = None,
        preference_tier: PreferenceTier | None = None,
        scheduled_for: datetime | None = None,
    ) -> NotificationCampaign:
        existing = await self._campaigns.get_by_idempotency_key(idempotency_key)
        if existing is not None:
            logger.info("notification_campaign_service.duplicate_create_skipped", extra={"campaign_id": str(existing.id)})
            return existing

        if not channels or any(c not in _VALID_CHANNELS for c in channels):
            raise ValidationException(f"channels must be a non-empty list of valid channels, got {channels!r}")
        if bool(notification_key) == bool(ad_hoc_content):
            raise ValidationException("exactly one of notification_key or ad_hoc_content must be provided")
        if not resolved_recipient_ids:
            raise ValidationException("resolved_recipient_ids must not be empty")

        campaign_id = uuid.uuid4()

        if ad_hoc_content is not None:
            if preference_tier is None:
                raise ValidationException("preference_tier is required when using ad_hoc_content")
            notification_key = f"campaign_adhoc_{campaign_id}"
            for channel_value in channels:
                channel = Channel(channel_value)
                content = ad_hoc_content.get(channel_value)
                if content is None:
                    raise ValidationException(f"ad_hoc_content is missing content for channel {channel_value!r}")
                template = await self._templates.create_template(
                    notification_key=notification_key, channel=channel, name=f"Campaign: {name}",
                    category=TemplateCategory.PRODUCT, preference_tier=preference_tier, is_system=True,
                )
                version = await self._templates.create_version(
                    template_id=template.id, content=content, created_by=created_by
                )
                await self._templates.publish_version(template_id=template.id, version_id=version.id)
        else:
            # Template-based: every selected channel must already have a
            # published version — checked here (not deferred to the
            # dispatch worker) so a misconfigured campaign fails at
            # creation, not silently under-delivers later.
            for channel_value in channels:
                channel = Channel(channel_value)
                template = await self._template_repo.get_by_key_channel(
                    notification_key=notification_key, channel=channel
                )
                if template is None or await self._template_versions.get_published_for_template(template.id) is None:
                    raise ValidationException(
                        f"No published template for notification_key={notification_key!r}, channel={channel_value!r}"
                    )

        campaign = NotificationCampaign(
            id=campaign_id, name=name, created_by=created_by, notification_key=notification_key,
            ad_hoc_content=ad_hoc_content, segment_filter=segment_filter, channels=channels,
            status=CampaignStatus.DRAFT, scheduled_for=scheduled_for, audience_estimate=audience_estimate,
            idempotency_key=idempotency_key,
            resolved_recipient_ids=[str(uid) for uid in resolved_recipient_ids],
        )
        return await self._campaigns.create(campaign)

    async def get_campaign(self, campaign_id: uuid.UUID) -> NotificationCampaign:
        campaign = await self._campaigns.get_by_id(campaign_id)
        if campaign is None:
            raise NotFoundException("Campaign not found")
        return campaign

    async def get_campaign_status_counts(self, campaign_id: uuid.UUID) -> dict[str, int]:
        await self.get_campaign(campaign_id)  # 404s if unknown
        return await self._deliveries.count_by_status_for_campaign(campaign_id)

    async def list_campaigns(self, **kwargs) -> tuple[list[NotificationCampaign], int]:
        return await self._campaigns.list_page(**kwargs)

    async def commit_to_send(self, campaign_id: uuid.UUID) -> NotificationCampaign:
        """DRAFT -> SCHEDULED (a future `scheduled_for`) or SENDING
        (immediate) — the action `notifications.send` gates in
        admin-service. Audience/content are NOT re-resolved here; both
        were frozen at `create_campaign` time."""
        campaign = await self.get_campaign(campaign_id)
        if campaign.status != CampaignStatus.DRAFT:
            raise ConflictException(f"Campaign is {campaign.status.value}, not DRAFT — cannot commit to send")
        now = datetime.now(timezone.utc)
        campaign.status = (
            CampaignStatus.SCHEDULED if campaign.scheduled_for and campaign.scheduled_for > now
            else CampaignStatus.SENDING
        )
        return await self._campaigns.save(campaign)

    async def cancel_campaign(self, campaign_id: uuid.UUID) -> NotificationCampaign:
        campaign = await self.get_campaign(campaign_id)
        if campaign.status not in (CampaignStatus.DRAFT, CampaignStatus.SCHEDULED, CampaignStatus.SENDING):
            raise ConflictException(f"Campaign is {campaign.status.value} — cannot cancel")
        campaign.status = CampaignStatus.CANCELLED
        campaign.cancelled_at = datetime.now(timezone.utc)
        return await self._campaigns.save(campaign)

    # ------------------------------------------------------------------
    # Worker-facing (notification-scheduled-poller's campaign pass) —
    # never called from the admin-facing API above.
    # ------------------------------------------------------------------
    async def transition_due_scheduled_campaigns(self) -> int:
        """SCHEDULED -> SENDING once `scheduled_for` has arrived. Audience
        is NOT re-resolved here — `resolved_recipient_ids` was already
        frozen at `create_campaign` time, per this service's own module
        docstring."""
        now = datetime.now(timezone.utc)
        due = await self._campaigns.list_due_scheduled(now=now)
        for campaign in due:
            campaign.status = CampaignStatus.SENDING
            await self._campaigns.save(campaign)
        return len(due)

    async def process_sending_campaigns(self, *, rules_engine, batch_size: int) -> dict[str, int]:
        """Advances every SENDING campaign's `next_batch_offset` by up to
        `batch_size` recipients, fanning each batch out through
        `RulesEngineService.dispatch_campaign_batch` (the same preference/
        PUSH-fan-out/idempotency pipeline every other trigger type uses).
        A campaign whose whole `resolved_recipient_ids` list has been
        covered transitions to COMPLETED. Returns `{campaign_id: batch_
        size_processed}` for the worker's own tick log."""
        results: dict[str, int] = {}
        for campaign in await self._campaigns.list_sending():
            recipient_ids = campaign.resolved_recipient_ids or []
            batch = recipient_ids[campaign.next_batch_offset : campaign.next_batch_offset + batch_size]
            if batch:
                await rules_engine.dispatch_campaign_batch(
                    campaign_id=campaign.id, notification_key=campaign.notification_key,
                    channels=campaign.channels, recipient_user_ids=[uuid.UUID(uid) for uid in batch],
                )
                campaign.next_batch_offset += len(batch)
            if campaign.next_batch_offset >= len(recipient_ids):
                campaign.status = CampaignStatus.COMPLETED
            await self._campaigns.save(campaign)
            results[str(campaign.id)] = len(batch)
        return results
