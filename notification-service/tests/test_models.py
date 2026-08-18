"""Gate 1 (scaffold): pins the actual DB-level behavior of every constraint
declared in `docs/NOTIFICATION_PLATFORM_IMPLEMENTATION_PLAN.md` §5 — run
against the real, migrated `notification` schema (via `db_session`), not
mocked. No repositories/services exist yet (Gate 2+); these tests exercise
the models directly.
"""

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy.exc import IntegrityError

from app.models.device_token import DeviceToken
from app.models.enums import (
    CampaignStatus,
    Channel,
    DeliveryStatus,
    Platform,
    PreferenceTier,
    TemplateCategory,
    TemplateVersionStatus,
    TriggerType,
)
from app.models.in_app_notification import InAppNotification
from app.models.notification_campaign import NotificationCampaign
from app.models.notification_delivery import NotificationDelivery
from app.models.notification_preference import NotificationPreference
from app.models.notification_rule import NotificationRule
from app.models.notification_template import NotificationTemplate
from app.models.notification_template_version import NotificationTemplateVersion

pytestmark = pytest.mark.asyncio


def _template(**overrides) -> NotificationTemplate:
    # Gate 2's migration seeds a REAL `workflow_failed`/EMAIL row — this
    # helper deliberately uses a key that can never collide with it (or any
    # other real seed data), unlike Gate 1's original placeholder.
    defaults = dict(
        notification_key="test_generic_template", channel=Channel.EMAIL, name="Generic Test Template",
        category=TemplateCategory.AUTOMATION, preference_tier=PreferenceTier.OPTIONAL,
    )
    defaults.update(overrides)
    return NotificationTemplate(**defaults)


async def test_template_unique_key_channel_enforced(db_session):
    db_session.add(_template())
    await db_session.flush()

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(_template())
            await db_session.flush()


async def test_template_same_key_different_channel_is_allowed(db_session):
    db_session.add(_template(channel=Channel.EMAIL))
    db_session.add(_template(channel=Channel.PUSH))
    await db_session.flush()


async def test_at_most_one_published_version_per_template_enforced(db_session):
    template = _template()
    db_session.add(template)
    await db_session.flush()

    v1 = NotificationTemplateVersion(
        template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
        content={"subject": "v1"}, created_by=uuid.uuid4(),
    )
    db_session.add(v1)
    await db_session.flush()

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            v2 = NotificationTemplateVersion(
                template_id=template.id, version_number=2, status=TemplateVersionStatus.PUBLISHED,
                content={"subject": "v2"}, created_by=uuid.uuid4(),
            )
            db_session.add(v2)
            await db_session.flush()


async def test_multiple_draft_versions_of_the_same_template_are_allowed(db_session):
    """Only PUBLISHED is exclusive — DRAFT is not."""
    template = _template()
    db_session.add(template)
    await db_session.flush()

    db_session.add(
        NotificationTemplateVersion(
            template_id=template.id, version_number=1, status=TemplateVersionStatus.DRAFT,
            content={"subject": "a"}, created_by=uuid.uuid4(),
        )
    )
    db_session.add(
        NotificationTemplateVersion(
            template_id=template.id, version_number=2, status=TemplateVersionStatus.DRAFT,
            content={"subject": "b"}, created_by=uuid.uuid4(),
        )
    )
    await db_session.flush()


async def test_rollback_publishes_a_new_version_never_mutates_history(db_session):
    """Rollback = insert a new version copying an old one's content, then
    publish it — proven here by simply exercising the sequence end to end:
    publish v1, "roll back" by publishing v2 with v1's content, v1's own row
    is untouched."""
    template = _template()
    db_session.add(template)
    await db_session.flush()

    v1 = NotificationTemplateVersion(
        template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
        content={"subject": "original"}, created_by=uuid.uuid4(), published_at=datetime.now(timezone.utc),
    )
    db_session.add(v1)
    await db_session.flush()

    # Simulate "publish v2 (bad edit)" -> then "roll back to v1's content".
    v2 = NotificationTemplateVersion(
        template_id=template.id, version_number=2, status=TemplateVersionStatus.ARCHIVED,
        content={"subject": "bad edit"}, created_by=uuid.uuid4(),
    )
    db_session.add(v2)
    await db_session.flush()
    v1.status = TemplateVersionStatus.ARCHIVED
    await db_session.flush()

    v3_rollback = NotificationTemplateVersion(
        template_id=template.id, version_number=3, status=TemplateVersionStatus.PUBLISHED,
        content=dict(v1.content), created_by=uuid.uuid4(), published_at=datetime.now(timezone.utc),
    )
    db_session.add(v3_rollback)
    await db_session.flush()

    assert v1.content == {"subject": "original"}  # history untouched
    assert v3_rollback.content == {"subject": "original"}  # rollback copied it forward


async def test_rule_basic_insert(db_session):
    rule = NotificationRule(
        notification_key="workflow_failed", trigger_type=TriggerType.EVENT, trigger_source="workflow_step.failed",
        channels=["EMAIL", "IN_APP"],
    )
    db_session.add(rule)
    await db_session.flush()
    assert rule.enabled is True


async def test_campaign_idempotency_key_unique(db_session):
    key = f"campaign-{uuid.uuid4()}"
    db_session.add(
        NotificationCampaign(
            name="Test blast", created_by=uuid.uuid4(), segment_filter={}, channels=["EMAIL"],
            idempotency_key=key,
        )
    )
    await db_session.flush()

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                NotificationCampaign(
                    name="Duplicate submit", created_by=uuid.uuid4(), segment_filter={}, channels=["EMAIL"],
                    idempotency_key=key,
                )
            )
            await db_session.flush()


async def test_delivery_event_dedup_unique_when_triggering_event_id_set(db_session):
    recipient = uuid.uuid4()
    db_session.add(
        NotificationDelivery(
            notification_key="workflow_failed", channel=Channel.EMAIL, recipient_user_id=recipient,
            triggering_event_id="evt-123", status=DeliveryStatus.PENDING,
        )
    )
    await db_session.flush()

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                NotificationDelivery(
                    notification_key="workflow_failed", channel=Channel.EMAIL, recipient_user_id=recipient,
                    triggering_event_id="evt-123", status=DeliveryStatus.PENDING,
                )
            )
            await db_session.flush()


async def test_delivery_without_triggering_event_id_has_no_dedup_conflict(db_session):
    """The partial unique index only applies `WHERE triggering_event_id IS
    NOT NULL` — manual/campaign-only sends (no source event) must not
    collide with each other just because both are NULL."""
    recipient = uuid.uuid4()
    db_session.add(
        NotificationDelivery(
            notification_key="manual_blast", channel=Channel.EMAIL, recipient_user_id=recipient,
            status=DeliveryStatus.PENDING,
        )
    )
    db_session.add(
        NotificationDelivery(
            notification_key="manual_blast", channel=Channel.EMAIL, recipient_user_id=recipient,
            status=DeliveryStatus.PENDING,
        )
    )
    await db_session.flush()


async def test_delivery_campaign_dedup_unique(db_session):
    campaign = NotificationCampaign(
        name="Blast", created_by=uuid.uuid4(), segment_filter={}, channels=["EMAIL"],
        idempotency_key=f"campaign-{uuid.uuid4()}",
    )
    db_session.add(campaign)
    await db_session.flush()
    recipient = uuid.uuid4()

    db_session.add(
        NotificationDelivery(
            notification_key="manual_blast", channel=Channel.EMAIL, recipient_user_id=recipient,
            campaign_id=campaign.id, status=DeliveryStatus.PENDING,
        )
    )
    await db_session.flush()

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                NotificationDelivery(
                    notification_key="manual_blast", channel=Channel.EMAIL, recipient_user_id=recipient,
                    campaign_id=campaign.id, status=DeliveryStatus.PENDING,
                )
            )
            await db_session.flush()


async def test_delivery_campaign_push_device_dedup_unique_when_device_token_id_set(db_session):
    """Gate 7 audit finding (test-driven): a campaign's PUSH fan-out needs
    its OWN device-keyed dedup index, same reasoning as the event-dedup
    index's own PUSH carve-out (Gate 5) — the plain `(campaign_id, channel,
    recipient_user_id)` index can't distinguish a user's multiple devices."""
    campaign = NotificationCampaign(
        name="Push Blast", created_by=uuid.uuid4(), segment_filter={}, channels=["PUSH"],
        idempotency_key=f"campaign-{uuid.uuid4()}",
    )
    db_session.add(campaign)
    token = DeviceToken(
        user_id=uuid.uuid4(), platform=Platform.IOS, device_id="d1", credential={"device_token": "x"}
    )
    db_session.add(token)
    await db_session.flush()

    db_session.add(
        NotificationDelivery(
            notification_key="manual_push_blast", channel=Channel.PUSH, recipient_user_id=token.user_id,
            campaign_id=campaign.id, device_token_id=token.id, status=DeliveryStatus.PENDING,
        )
    )
    await db_session.flush()

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                NotificationDelivery(
                    notification_key="manual_push_blast", channel=Channel.PUSH, recipient_user_id=token.user_id,
                    campaign_id=campaign.id, device_token_id=token.id, status=DeliveryStatus.PENDING,
                )
            )
            await db_session.flush()


async def test_delivery_campaign_push_multi_device_same_campaign_is_allowed(db_session):
    """The exact scenario the audit finding above was caught by: two
    DIFFERENT devices for the same user/campaign must both get a row."""
    campaign = NotificationCampaign(
        name="Push Blast 2", created_by=uuid.uuid4(), segment_filter={}, channels=["PUSH"],
        idempotency_key=f"campaign-{uuid.uuid4()}",
    )
    db_session.add(campaign)
    user_id = uuid.uuid4()
    token_a = DeviceToken(user_id=user_id, platform=Platform.IOS, device_id="dev-a", credential={"device_token": "a"})
    token_b = DeviceToken(
        user_id=user_id, platform=Platform.ANDROID, device_id="dev-b", credential={"registration_token": "b"}
    )
    db_session.add_all([token_a, token_b])
    await db_session.flush()

    db_session.add(
        NotificationDelivery(
            notification_key="manual_push_blast_2", channel=Channel.PUSH, recipient_user_id=user_id,
            campaign_id=campaign.id, device_token_id=token_a.id, status=DeliveryStatus.PENDING,
        )
    )
    db_session.add(
        NotificationDelivery(
            notification_key="manual_push_blast_2", channel=Channel.PUSH, recipient_user_id=user_id,
            campaign_id=campaign.id, device_token_id=token_b.id, status=DeliveryStatus.PENDING,
        )
    )
    await db_session.flush()  # no IntegrityError — different devices, same campaign


async def test_delivery_push_device_dedup_unique_when_device_token_id_set(db_session):
    token = DeviceToken(
        user_id=uuid.uuid4(), platform=Platform.IOS, device_id="d1", credential={"device_token": "x"}
    )
    db_session.add(token)
    await db_session.flush()

    db_session.add(
        NotificationDelivery(
            notification_key="workflow_failed", channel=Channel.PUSH, recipient_user_id=token.user_id,
            device_token_id=token.id, triggering_event_id="evt-push-1", status=DeliveryStatus.PENDING,
        )
    )
    await db_session.flush()

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                NotificationDelivery(
                    notification_key="workflow_failed", channel=Channel.PUSH, recipient_user_id=token.user_id,
                    device_token_id=token.id, triggering_event_id="evt-push-1", status=DeliveryStatus.PENDING,
                )
            )
            await db_session.flush()


async def test_delivery_push_multi_device_same_event_is_allowed(db_session):
    """Plan §12: PUSH fans out one row per device — two DIFFERENT devices
    for the same user/event must not collide with each other."""
    user_id = uuid.uuid4()
    token_a = DeviceToken(
        user_id=user_id, platform=Platform.IOS, device_id="dev-a", credential={"device_token": "a"}
    )
    token_b = DeviceToken(
        user_id=user_id, platform=Platform.ANDROID, device_id="dev-b", credential={"registration_token": "b"}
    )
    db_session.add_all([token_a, token_b])
    await db_session.flush()

    db_session.add(
        NotificationDelivery(
            notification_key="workflow_failed", channel=Channel.PUSH, recipient_user_id=user_id,
            device_token_id=token_a.id, triggering_event_id="evt-push-2", status=DeliveryStatus.PENDING,
        )
    )
    db_session.add(
        NotificationDelivery(
            notification_key="workflow_failed", channel=Channel.PUSH, recipient_user_id=user_id,
            device_token_id=token_b.id, triggering_event_id="evt-push-2", status=DeliveryStatus.PENDING,
        )
    )
    await db_session.flush()  # no IntegrityError — different devices, same event


async def test_delivery_event_dedup_excludes_push_channel(db_session):
    """The original per-recipient dedup index (Gate 2) is narrowed (Gate 5)
    to `channel != 'PUSH'` — pins that a user's two devices for one PUSH
    event don't collide on THIS index (they're kept apart by the PUSH-only
    index instead, tested above). Would have raised `IntegrityError`
    against the pre-Gate-5 index shape."""
    user_id = uuid.uuid4()
    token_a = DeviceToken(
        user_id=user_id, platform=Platform.IOS, device_id="dev-c", credential={"device_token": "c"}
    )
    token_b = DeviceToken(
        user_id=user_id, platform=Platform.IOS, device_id="dev-d", credential={"device_token": "d"}
    )
    db_session.add_all([token_a, token_b])
    await db_session.flush()

    db_session.add(
        NotificationDelivery(
            notification_key="workflow_failed", channel=Channel.PUSH, recipient_user_id=user_id,
            device_token_id=token_a.id, triggering_event_id="evt-push-3", status=DeliveryStatus.PENDING,
        )
    )
    db_session.add(
        NotificationDelivery(
            notification_key="workflow_failed", channel=Channel.PUSH, recipient_user_id=user_id,
            device_token_id=token_b.id, triggering_event_id="evt-push-3", status=DeliveryStatus.PENDING,
        )
    )
    await db_session.flush()


async def test_preference_unique_user_id(db_session):
    user_id = uuid.uuid4()
    db_session.add(NotificationPreference(user_id=user_id))
    await db_session.flush()

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(NotificationPreference(user_id=user_id))
            await db_session.flush()


async def test_preference_defaults(db_session):
    pref = NotificationPreference(user_id=uuid.uuid4())
    db_session.add(pref)
    await db_session.flush()
    await db_session.refresh(pref)
    assert pref.marketing_opt_in is False
    assert pref.optional_channels == {"email": True, "push": True, "in_app": True}


async def test_device_token_upsert_key_unique(db_session):
    user_id = uuid.uuid4()
    db_session.add(
        DeviceToken(
            user_id=user_id, platform=Platform.IOS, device_id="device-1", credential={"token": "abc"},
        )
    )
    await db_session.flush()

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                DeviceToken(
                    user_id=user_id, platform=Platform.IOS, device_id="device-1", credential={"token": "def"},
                )
            )
            await db_session.flush()


async def test_device_token_web_platform_stores_subscription_object(db_session):
    token = DeviceToken(
        user_id=uuid.uuid4(), platform=Platform.WEB, device_id="web-device-1",
        credential={"endpoint": "https://push.example/x", "keys": {"p256dh": "a", "auth": "b"}},
    )
    db_session.add(token)
    await db_session.flush()
    await db_session.refresh(token)
    assert token.credential["endpoint"] == "https://push.example/x"
    assert token.is_valid is True


async def test_in_app_notification_basic_insert(db_session):
    notif = InAppNotification(
        user_id=uuid.uuid4(), notification_key="workflow_failed", title="Workflow failed",
        body="Automation X stopped",
    )
    db_session.add(notif)
    await db_session.flush()
    assert notif.is_read is False


async def test_in_app_notification_delivery_id_unique_enforced(db_session):
    """Gate 3 audit finding — see the model's own docstring: a duplicate
    `delivery_id` must be rejected at the DB level, the same idempotency
    guarantee every other dispatch-adjacent table in this schema has."""
    delivery = NotificationDelivery(
        notification_key="k", channel=Channel.IN_APP, recipient_user_id=uuid.uuid4(),
        triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.PENDING,
    )
    db_session.add(delivery)
    await db_session.flush()

    db_session.add(
        InAppNotification(user_id=uuid.uuid4(), notification_key="k", delivery_id=delivery.id, title="t", body="b")
    )
    await db_session.flush()

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                InAppNotification(
                    user_id=uuid.uuid4(), notification_key="k", delivery_id=delivery.id, title="t2", body="b2"
                )
            )
            await db_session.flush()


async def test_in_app_notification_null_delivery_id_has_no_uniqueness_conflict(db_session):
    """Two ad-hoc/no-delivery in-app rows (neither Gate 3's dispatch path
    produces these today, but the partial index must not accidentally
    block a future one) never collide just because both are NULL."""
    db_session.add(InAppNotification(user_id=uuid.uuid4(), notification_key="k", title="t", body="b"))
    db_session.add(InAppNotification(user_id=uuid.uuid4(), notification_key="k", title="t2", body="b2"))
    await db_session.flush()


async def test_campaign_status_default_is_draft(db_session):
    campaign = NotificationCampaign(
        name="Blast", created_by=uuid.uuid4(), segment_filter={}, channels=["EMAIL"],
        idempotency_key=f"campaign-{uuid.uuid4()}",
    )
    db_session.add(campaign)
    await db_session.flush()
    await db_session.refresh(campaign)
    assert campaign.status == CampaignStatus.DRAFT
