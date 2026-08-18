"""`NotificationCampaignService` — manual campaign create/commit/cancel and
the worker-facing batch-fan-out methods (plan §5/H2, Gate 7). A fake
`EmailProvider` stands in for real SMTP (unused by anything here except
`NotificationTemplateService`'s own constructor requirement).
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import Settings
from app.models.enums import CampaignStatus, Channel, DeliveryStatus, PreferenceTier, TemplateCategory, TemplateVersionStatus
from app.models.notification_template import NotificationTemplate
from app.models.notification_template_version import NotificationTemplateVersion
from app.providers.base import ProviderResult
from app.repositories.device_token_repository import DeviceTokenRepository
from app.repositories.notification_campaign_repository import NotificationCampaignRepository
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_preference_repository import NotificationPreferenceRepository
from app.repositories.notification_rule_repository import NotificationRuleRepository
from app.repositories.notification_template_repository import NotificationTemplateRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository
from app.services.notification_campaign_service import NotificationCampaignService
from app.services.notification_template_service import NotificationTemplateService
from app.services.rules_engine_service import RulesEngineService
from sendlo_shared.exceptions import ConflictException, ValidationException

pytestmark = pytest.mark.asyncio


class _FakeEmailProvider:
    async def send(self, **kwargs):
        return ProviderResult(success=True)


def _service(db_session) -> NotificationCampaignService:
    return NotificationCampaignService(
        campaign_repo=NotificationCampaignRepository(db_session),
        delivery_repo=NotificationDeliveryRepository(db_session),
        template_service=NotificationTemplateService(
            template_repo=NotificationTemplateRepository(db_session),
            version_repo=NotificationTemplateVersionRepository(db_session),
            delivery_repo=NotificationDeliveryRepository(db_session),
            email_provider=_FakeEmailProvider(),
        ),
        template_repo=NotificationTemplateRepository(db_session),
        template_version_repo=NotificationTemplateVersionRepository(db_session),
    )


def _rules_engine(db_session) -> RulesEngineService:
    return RulesEngineService(
        settings=Settings(),
        rule_repo=NotificationRuleRepository(db_session),
        template_repo=NotificationTemplateRepository(db_session),
        template_version_repo=NotificationTemplateVersionRepository(db_session),
        delivery_repo=NotificationDeliveryRepository(db_session),
        preference_repo=NotificationPreferenceRepository(db_session),
        device_token_repo=DeviceTokenRepository(db_session),
    )


async def _seed_published_template(db_session, *, notification_key: str, channel: Channel) -> None:
    template = await NotificationTemplateRepository(db_session).create(
        NotificationTemplate(
            notification_key=notification_key, channel=channel, name="Test", category=TemplateCategory.PRODUCT,
            preference_tier=PreferenceTier.OPTIONAL,
        )
    )
    content = {"subject": "s", "blocks": []} if channel == Channel.EMAIL else {"title": "t", "body": "b"}
    await NotificationTemplateVersionRepository(db_session).create(
        NotificationTemplateVersion(
            template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED, content=content,
            created_by=uuid.uuid4(),
        )
    )


async def test_create_campaign_with_template_succeeds(db_session):
    await _seed_published_template(db_session, notification_key="test_camp_tpl", channel=Channel.EMAIL)
    service = _service(db_session)

    campaign = await service.create_campaign(
        name="Spring sale", created_by=uuid.uuid4(), channels=["EMAIL"], segment_filter={"plan_id": str(uuid.uuid4())},
        resolved_recipient_ids=[uuid.uuid4(), uuid.uuid4()], audience_estimate=2,
        idempotency_key=f"idem-{uuid.uuid4()}", notification_key="test_camp_tpl",
    )

    assert campaign.status.value == "DRAFT"
    assert campaign.notification_key == "test_camp_tpl"


async def test_create_campaign_is_idempotent(db_session):
    await _seed_published_template(db_session, notification_key="test_camp_idem", channel=Channel.EMAIL)
    service = _service(db_session)
    key = f"idem-{uuid.uuid4()}"

    first = await service.create_campaign(
        name="A", created_by=uuid.uuid4(), channels=["EMAIL"], segment_filter={},
        resolved_recipient_ids=[uuid.uuid4()], audience_estimate=1, idempotency_key=key,
        notification_key="test_camp_idem",
    )
    second = await service.create_campaign(
        name="A (retry)", created_by=uuid.uuid4(), channels=["EMAIL"], segment_filter={},
        resolved_recipient_ids=[uuid.uuid4()], audience_estimate=1, idempotency_key=key,
        notification_key="test_camp_idem",
    )

    assert second.id == first.id
    assert second.name == "A"  # the retry's different payload never overwrote the original


async def test_create_campaign_requires_exactly_one_content_source(db_session):
    service = _service(db_session)
    with pytest.raises(ValidationException):
        await service.create_campaign(
            name="A", created_by=uuid.uuid4(), channels=["EMAIL"], segment_filter={},
            resolved_recipient_ids=[uuid.uuid4()], audience_estimate=1, idempotency_key=f"idem-{uuid.uuid4()}",
            notification_key=None, ad_hoc_content=None,
        )
    with pytest.raises(ValidationException):
        await service.create_campaign(
            name="A", created_by=uuid.uuid4(), channels=["EMAIL"], segment_filter={},
            resolved_recipient_ids=[uuid.uuid4()], audience_estimate=1, idempotency_key=f"idem-{uuid.uuid4()}",
            notification_key="x", ad_hoc_content={"EMAIL": {"subject": "s", "blocks": []}},
        )


async def test_create_campaign_requires_non_empty_audience(db_session):
    await _seed_published_template(db_session, notification_key="test_camp_empty", channel=Channel.EMAIL)
    service = _service(db_session)
    with pytest.raises(ValidationException):
        await service.create_campaign(
            name="A", created_by=uuid.uuid4(), channels=["EMAIL"], segment_filter={},
            resolved_recipient_ids=[], audience_estimate=0, idempotency_key=f"idem-{uuid.uuid4()}",
            notification_key="test_camp_empty",
        )


async def test_create_campaign_rejects_missing_published_template(db_session):
    service = _service(db_session)
    with pytest.raises(ValidationException):
        await service.create_campaign(
            name="A", created_by=uuid.uuid4(), channels=["EMAIL"], segment_filter={},
            resolved_recipient_ids=[uuid.uuid4()], audience_estimate=1, idempotency_key=f"idem-{uuid.uuid4()}",
            notification_key="does_not_exist_key",
        )


async def test_create_campaign_with_ad_hoc_content_creates_a_synthetic_published_template(db_session):
    service = _service(db_session)

    campaign = await service.create_campaign(
        name="Custom blast", created_by=uuid.uuid4(), channels=["EMAIL", "IN_APP"], segment_filter={},
        resolved_recipient_ids=[uuid.uuid4()], audience_estimate=1, idempotency_key=f"idem-{uuid.uuid4()}",
        ad_hoc_content={
            "EMAIL": {"subject": "Hello", "blocks": [{"type": "text", "text": "Static content"}]},
            "IN_APP": {"title": "Hello", "body": "Static content"},
        },
        preference_tier=PreferenceTier.OPTIONAL,
    )

    assert campaign.notification_key == f"campaign_adhoc_{campaign.id}"
    email_template = await NotificationTemplateRepository(db_session).get_by_key_channel(
        notification_key=campaign.notification_key, channel=Channel.EMAIL
    )
    assert email_template is not None
    version = await NotificationTemplateVersionRepository(db_session).get_published_for_template(email_template.id)
    assert version is not None
    assert version.content["subject"] == "Hello"


async def test_create_campaign_ad_hoc_rejects_template_variables(db_session):
    """Campaigns broadcast static content only — no per-recipient
    personalization is resolved for a campaign audience, so any
    `{{token}}` in ad-hoc content is rejected (via the exact same
    `create_version` variable-allowlist validation templates already use;
    the synthetic key has no allowlist entry, so nothing is ever
    permitted)."""
    service = _service(db_session)
    with pytest.raises(ValidationException):
        await service.create_campaign(
            name="A", created_by=uuid.uuid4(), channels=["EMAIL"], segment_filter={},
            resolved_recipient_ids=[uuid.uuid4()], audience_estimate=1, idempotency_key=f"idem-{uuid.uuid4()}",
            ad_hoc_content={"EMAIL": {"subject": "Hi {{user_name}}", "blocks": []}},
            preference_tier=PreferenceTier.OPTIONAL,
        )


async def test_create_campaign_ad_hoc_requires_preference_tier(db_session):
    service = _service(db_session)
    with pytest.raises(ValidationException):
        await service.create_campaign(
            name="A", created_by=uuid.uuid4(), channels=["EMAIL"], segment_filter={},
            resolved_recipient_ids=[uuid.uuid4()], audience_estimate=1, idempotency_key=f"idem-{uuid.uuid4()}",
            ad_hoc_content={"EMAIL": {"subject": "s", "blocks": []}}, preference_tier=None,
        )


async def test_commit_to_send_without_scheduled_for_goes_straight_to_sending(db_session):
    await _seed_published_template(db_session, notification_key="test_camp_commit1", channel=Channel.EMAIL)
    service = _service(db_session)
    campaign = await service.create_campaign(
        name="A", created_by=uuid.uuid4(), channels=["EMAIL"], segment_filter={},
        resolved_recipient_ids=[uuid.uuid4()], audience_estimate=1, idempotency_key=f"idem-{uuid.uuid4()}",
        notification_key="test_camp_commit1",
    )

    committed = await service.commit_to_send(campaign.id)

    assert committed.status.value == "SENDING"


async def test_commit_to_send_with_future_scheduled_for_becomes_scheduled(db_session):
    await _seed_published_template(db_session, notification_key="test_camp_commit2", channel=Channel.EMAIL)
    service = _service(db_session)
    campaign = await service.create_campaign(
        name="A", created_by=uuid.uuid4(), channels=["EMAIL"], segment_filter={},
        resolved_recipient_ids=[uuid.uuid4()], audience_estimate=1, idempotency_key=f"idem-{uuid.uuid4()}",
        notification_key="test_camp_commit2", scheduled_for=datetime.now(timezone.utc) + timedelta(days=1),
    )

    committed = await service.commit_to_send(campaign.id)

    assert committed.status.value == "SCHEDULED"


async def test_commit_to_send_rejects_a_non_draft_campaign(db_session):
    await _seed_published_template(db_session, notification_key="test_camp_commit3", channel=Channel.EMAIL)
    service = _service(db_session)
    campaign = await service.create_campaign(
        name="A", created_by=uuid.uuid4(), channels=["EMAIL"], segment_filter={},
        resolved_recipient_ids=[uuid.uuid4()], audience_estimate=1, idempotency_key=f"idem-{uuid.uuid4()}",
        notification_key="test_camp_commit3",
    )
    await service.commit_to_send(campaign.id)  # DRAFT -> SENDING

    with pytest.raises(ConflictException):
        await service.commit_to_send(campaign.id)  # already SENDING


async def test_cancel_campaign_from_draft(db_session):
    await _seed_published_template(db_session, notification_key="test_camp_cancel1", channel=Channel.EMAIL)
    service = _service(db_session)
    campaign = await service.create_campaign(
        name="A", created_by=uuid.uuid4(), channels=["EMAIL"], segment_filter={},
        resolved_recipient_ids=[uuid.uuid4()], audience_estimate=1, idempotency_key=f"idem-{uuid.uuid4()}",
        notification_key="test_camp_cancel1",
    )

    cancelled = await service.cancel_campaign(campaign.id)

    assert cancelled.status.value == "CANCELLED"
    assert cancelled.cancelled_at is not None


async def test_cancel_campaign_rejects_a_completed_campaign(db_session):
    await _seed_published_template(db_session, notification_key="test_camp_cancel2", channel=Channel.EMAIL)
    service = _service(db_session)
    campaign = await service.create_campaign(
        name="A", created_by=uuid.uuid4(), channels=["EMAIL"], segment_filter={},
        resolved_recipient_ids=[uuid.uuid4()], audience_estimate=1, idempotency_key=f"idem-{uuid.uuid4()}",
        notification_key="test_camp_cancel2",
    )
    from app.models.enums import CampaignStatus
    campaign.status = CampaignStatus.COMPLETED
    await NotificationCampaignRepository(db_session).save(campaign)

    with pytest.raises(ConflictException):
        await service.cancel_campaign(campaign.id)


async def test_transition_due_scheduled_campaigns(db_session):
    await _seed_published_template(db_session, notification_key="test_camp_due", channel=Channel.EMAIL)
    service = _service(db_session)
    # Scheduled in the FUTURE at commit time, so `commit_to_send` produces
    # SCHEDULED (not an immediate SENDING) — matching real usage, where a
    # campaign is scheduled well ahead of when it's actually due.
    campaign = await service.create_campaign(
        name="A", created_by=uuid.uuid4(), channels=["EMAIL"], segment_filter={},
        resolved_recipient_ids=[uuid.uuid4()], audience_estimate=1, idempotency_key=f"idem-{uuid.uuid4()}",
        notification_key="test_camp_due", scheduled_for=datetime.now(timezone.utc) + timedelta(days=1),
    )
    committed = await service.commit_to_send(campaign.id)
    assert committed.status.value == "SCHEDULED"

    # Simulate time having passed: move `scheduled_for` into the past
    # directly, the same way a real clock tick would make it due.
    committed.scheduled_for = datetime.now(timezone.utc) - timedelta(seconds=1)
    from app.repositories.notification_campaign_repository import NotificationCampaignRepository
    await NotificationCampaignRepository(db_session).save(committed)

    transitioned = await service.transition_due_scheduled_campaigns()

    assert transitioned >= 1
    refreshed = await service.get_campaign(campaign.id)
    assert refreshed.status.value == "SENDING"


async def test_get_campaign_status_counts_reflects_real_deliveries(db_session):
    await _seed_published_template(db_session, notification_key="test_camp_counts", channel=Channel.EMAIL)
    service = _service(db_session)
    recipient = uuid.uuid4()
    campaign = await service.create_campaign(
        name="A", created_by=uuid.uuid4(), channels=["EMAIL"], segment_filter={},
        resolved_recipient_ids=[recipient], audience_estimate=1, idempotency_key=f"idem-{uuid.uuid4()}",
        notification_key="test_camp_counts",
    )
    from app.models.notification_delivery import NotificationDelivery
    db_session.add(
        NotificationDelivery(
            notification_key="test_camp_counts", channel=Channel.EMAIL, recipient_user_id=recipient,
            campaign_id=campaign.id, status=DeliveryStatus.SENT,
        )
    )
    await db_session.flush()

    counts = await service.get_campaign_status_counts(campaign.id)

    assert counts.get("SENT") == 1


# ----------------------------------------------------------------------
# `process_sending_campaigns` — the worker's own batch-fan-out method,
# exercised against a real `RulesEngineService` (not a fake), since its
# whole point is proving the campaign path really does go through the
# SAME preference/PUSH/idempotency pipeline as everything else.
# ----------------------------------------------------------------------
async def test_process_sending_campaigns_dispatches_a_batch_and_advances_the_cursor(db_session):
    await _seed_published_template(db_session, notification_key="test_camp_batch1", channel=Channel.EMAIL)
    service = _service(db_session)
    recipients = [uuid.uuid4() for _ in range(3)]
    campaign = await service.create_campaign(
        name="A", created_by=uuid.uuid4(), channels=["EMAIL"], segment_filter={},
        resolved_recipient_ids=recipients, audience_estimate=3, idempotency_key=f"idem-{uuid.uuid4()}",
        notification_key="test_camp_batch1",
    )
    await service.commit_to_send(campaign.id)  # -> SENDING

    results = await service.process_sending_campaigns(rules_engine=_rules_engine(db_session), batch_size=2)

    assert results[str(campaign.id)] == 2  # only 2 of 3 processed this tick
    refreshed = await service.get_campaign(campaign.id)
    assert refreshed.next_batch_offset == 2
    assert refreshed.status.value == "SENDING"  # not done yet
    _, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_camp_batch1"
    )
    assert total == 2


async def test_process_sending_campaigns_completes_once_the_whole_audience_is_covered(db_session):
    await _seed_published_template(db_session, notification_key="test_camp_batch2", channel=Channel.EMAIL)
    service = _service(db_session)
    recipients = [uuid.uuid4(), uuid.uuid4()]
    campaign = await service.create_campaign(
        name="A", created_by=uuid.uuid4(), channels=["EMAIL"], segment_filter={},
        resolved_recipient_ids=recipients, audience_estimate=2, idempotency_key=f"idem-{uuid.uuid4()}",
        notification_key="test_camp_batch2",
    )
    await service.commit_to_send(campaign.id)

    await service.process_sending_campaigns(rules_engine=_rules_engine(db_session), batch_size=500)

    refreshed = await service.get_campaign(campaign.id)
    assert refreshed.status.value == "COMPLETED"
    assert refreshed.next_batch_offset == 2
    _, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_camp_batch2"
    )
    assert total == 2


async def test_process_sending_campaigns_is_idempotent_across_repeated_ticks(db_session):
    """Re-processing an ALREADY-covered range (e.g. the worker crashing
    after fan-out but before the cursor/status save, then retrying the
    same window) must not create duplicate deliveries — the campaign
    dedup index, not application-level bookkeeping alone, is the real
    guarantee here."""
    await _seed_published_template(db_session, notification_key="test_camp_batch3", channel=Channel.EMAIL)
    service = _service(db_session)
    recipient = uuid.uuid4()
    campaign = await service.create_campaign(
        name="A", created_by=uuid.uuid4(), channels=["EMAIL"], segment_filter={},
        resolved_recipient_ids=[recipient], audience_estimate=1, idempotency_key=f"idem-{uuid.uuid4()}",
        notification_key="test_camp_batch3",
    )
    await service.commit_to_send(campaign.id)

    rules_engine = _rules_engine(db_session)
    await service.process_sending_campaigns(rules_engine=rules_engine, batch_size=500)
    # Force it back to SENDING with the cursor rewound, simulating a crash
    # right before the save — the fan-out call itself already happened once.
    campaign_repo = NotificationCampaignRepository(db_session)
    refreshed = await campaign_repo.get_by_id(campaign.id)
    refreshed.status = CampaignStatus.SENDING
    refreshed.next_batch_offset = 0
    await campaign_repo.save(refreshed)

    await service.process_sending_campaigns(rules_engine=rules_engine, batch_size=500)

    _, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_camp_batch3"
    )
    assert total == 1  # still exactly one delivery, not two


async def test_process_sending_campaigns_ignores_non_sending_campaigns(db_session):
    await _seed_published_template(db_session, notification_key="test_camp_batch4", channel=Channel.EMAIL)
    service = _service(db_session)
    campaign = await service.create_campaign(
        name="A", created_by=uuid.uuid4(), channels=["EMAIL"], segment_filter={},
        resolved_recipient_ids=[uuid.uuid4()], audience_estimate=1, idempotency_key=f"idem-{uuid.uuid4()}",
        notification_key="test_camp_batch4",
    )  # left in DRAFT — never committed

    results = await service.process_sending_campaigns(rules_engine=_rules_engine(db_session), batch_size=500)

    assert str(campaign.id) not in results
    _, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_camp_batch4"
    )
    assert total == 0
