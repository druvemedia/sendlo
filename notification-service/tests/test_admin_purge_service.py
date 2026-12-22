"""Integration tests for `AdminPurgeService` (Gate 9) — the notification-
service step of admin-service's cross-service user hard-delete saga. Each
test seeds real rows via the repositories directly (same convention as
every other Gate's repository/service tests in this file), runs `purge_
user`, and asserts: only the target user's data is gone, everyone else's
data survives, and shared/global content (templates, rules, the campaign
row itself) is never touched.
"""

import uuid

import pytest

from app.models.enums import Channel, DeliveryStatus, Platform, TriggerType
from app.models.in_app_notification import InAppNotification
from app.models.notification_campaign import NotificationCampaign
from app.models.notification_delivery import NotificationDelivery
from app.models.notification_rule import NotificationRule
from app.repositories.device_token_repository import DeviceTokenRepository
from app.repositories.in_app_notification_repository import InAppNotificationRepository
from app.repositories.notification_campaign_repository import NotificationCampaignRepository
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_preference_repository import NotificationPreferenceRepository
from app.repositories.notification_rule_repository import NotificationRuleRepository
from app.services.admin_purge_service import AdminPurgeService

pytestmark = pytest.mark.asyncio


def _campaign(**overrides):
    defaults = dict(
        name="Purge Test Campaign", created_by=uuid.uuid4(), notification_key="test_campaign_key",
        segment_filter={}, channels=["EMAIL"], idempotency_key=f"idem-{uuid.uuid4()}",
    )
    defaults.update(overrides)
    return NotificationCampaign(**defaults)


def _service(db_session) -> AdminPurgeService:
    return AdminPurgeService(
        preference_repo=NotificationPreferenceRepository(db_session),
        device_token_repo=DeviceTokenRepository(db_session),
        in_app_repo=InAppNotificationRepository(db_session),
        delivery_repo=NotificationDeliveryRepository(db_session),
        campaign_repo=NotificationCampaignRepository(db_session),
    )


async def _seed_full_user(db_session, user_id: uuid.UUID) -> dict:
    """Preferences, 2 device tokens, an EMAIL delivery, a PUSH delivery
    tied to one of the device tokens, an in-app notification tied to a
    third IN_APP delivery, and campaign membership — one of every category
    of user-owned notification data identified in this gate's audit."""
    pref_repo = NotificationPreferenceRepository(db_session)
    device_repo = DeviceTokenRepository(db_session)
    delivery_repo = NotificationDeliveryRepository(db_session)
    in_app_repo = InAppNotificationRepository(db_session)
    campaign_repo = NotificationCampaignRepository(db_session)

    await pref_repo.get_or_create_for_user(user_id)
    ios_token = await device_repo.upsert(
        user_id=user_id, platform=Platform.IOS, device_id="seed-ios", credential={"device_token": "x"}
    )
    await device_repo.upsert(
        user_id=user_id, platform=Platform.ANDROID, device_id="seed-android", credential={"registration_token": "y"}
    )
    email_delivery = await delivery_repo.create_if_not_duplicate(
        NotificationDelivery(
            notification_key="workflow_failed", channel=Channel.EMAIL, recipient_user_id=user_id,
            triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.SENT,
        )
    )
    await delivery_repo.create_if_not_duplicate(
        NotificationDelivery(
            notification_key="workflow_failed", channel=Channel.PUSH, recipient_user_id=user_id,
            device_token_id=ios_token.id, triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.SENT,
        )
    )
    in_app_delivery = await delivery_repo.create_if_not_duplicate(
        NotificationDelivery(
            notification_key="workflow_failed", channel=Channel.IN_APP, recipient_user_id=user_id,
            triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.SENT,
        )
    )
    await in_app_repo.create_if_not_duplicate(
        InAppNotification(user_id=user_id, notification_key="workflow_failed", title="T", body="B", delivery_id=in_app_delivery.id)
    )
    campaign = await campaign_repo.create(
        _campaign(resolved_recipient_ids=[str(user_id), str(uuid.uuid4())], next_batch_offset=0)
    )

    return {"email_delivery_id": email_delivery.id, "campaign_id": campaign.id}


async def test_purge_user_removes_every_owned_row(db_session):
    user_id = uuid.uuid4()
    seeded = await _seed_full_user(db_session, user_id)

    result = await _service(db_session).purge_user(user_id)

    assert result == {
        "in_app_notifications_deleted": 1,
        "notification_deliveries_deleted": 3,
        "device_tokens_deleted": 2,
        "notification_preferences_deleted": 1,
        "campaigns_recipient_reference_removed": 1,
        "notification_condition_states_deleted": 0,
        "purged_subject_tombstone_new": 1,  # H1 / M-1: late-event marker written
    }
    assert await NotificationPreferenceRepository(db_session).get_for_user(user_id) is None
    assert await DeviceTokenRepository(db_session).list_all_for_user(user_id) == []
    items, total = await InAppNotificationRepository(db_session).list_page_for_user(user_id=user_id, offset=0, limit=10)
    assert total == 0
    assert await NotificationDeliveryRepository(db_session).get_by_id(seeded["email_delivery_id"]) is None

    # The campaign itself survives — only the recipient reference is gone.
    campaign = await NotificationCampaignRepository(db_session).get_by_id(seeded["campaign_id"])
    assert campaign is not None
    assert str(user_id) not in campaign.resolved_recipient_ids


async def test_purge_user_never_touches_another_users_data(db_session):
    target, other = uuid.uuid4(), uuid.uuid4()
    await _seed_full_user(db_session, target)
    await _seed_full_user(db_session, other)

    await _service(db_session).purge_user(target)

    assert await NotificationPreferenceRepository(db_session).get_for_user(other) is not None
    assert len(await DeviceTokenRepository(db_session).list_all_for_user(other)) == 2
    _, other_in_app_total = await InAppNotificationRepository(db_session).list_page_for_user(user_id=other, offset=0, limit=10)
    assert other_in_app_total == 1
    _, other_deliveries_total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=100, recipient_user_id=other
    )
    assert other_deliveries_total == 3


async def test_purge_user_never_deletes_global_templates_rules_or_the_campaign_row(db_session):
    """Explicit negative assertion per the audit's retention boundary —
    shared/global content must survive a purge regardless of what user
    data is being deleted."""
    user_id = uuid.uuid4()
    seeded = await _seed_full_user(db_session, user_id)
    rule = await NotificationRuleRepository(db_session).create(
        NotificationRule(
            notification_key="global_rule_untouched", trigger_type=TriggerType.EVENT,
            trigger_source="workflow_step.failed", channels=["EMAIL"],
        )
    )

    await _service(db_session).purge_user(user_id)

    assert await NotificationRuleRepository(db_session).get_by_id(rule.id) is not None
    assert await NotificationCampaignRepository(db_session).get_by_id(seeded["campaign_id"]) is not None


async def test_purge_user_is_idempotent(db_session):
    user_id = uuid.uuid4()
    await _seed_full_user(db_session, user_id)
    service = _service(db_session)

    first = await service.purge_user(user_id)
    assert first["notification_preferences_deleted"] == 1

    second = await service.purge_user(user_id)

    assert second == {
        "in_app_notifications_deleted": 0,
        "notification_deliveries_deleted": 0,
        "device_tokens_deleted": 0,
        "notification_preferences_deleted": 0,
        "campaigns_recipient_reference_removed": 0,
        "notification_condition_states_deleted": 0,
        "purged_subject_tombstone_new": 0,  # idempotent: the marker already exists
    }


async def test_purge_user_with_nothing_to_delete_is_a_safe_no_op(db_session):
    result = await _service(db_session).purge_user(uuid.uuid4())

    assert result == {
        "in_app_notifications_deleted": 0,
        "notification_deliveries_deleted": 0,
        "device_tokens_deleted": 0,
        "notification_preferences_deleted": 0,
        "campaigns_recipient_reference_removed": 0,
        "notification_condition_states_deleted": 0,
        "purged_subject_tombstone_new": 1,  # H1 / M-1: the marker is written even when nothing else existed
    }
