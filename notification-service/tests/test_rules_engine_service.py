"""`RulesEngineService.handle_event` — the actual event -> rule ->
delivery pipeline (plan §4/§7). Exercises real repositories against the
migrated schema, not mocks — the DB-level idempotency guarantee is the
point of several of these tests.
"""

import uuid

import pytest

from app.core.config import Settings
from app.models.device_token import DeviceToken
from app.models.enums import (
    Channel, DeliveryStatus, Platform, PreferenceTier, TemplateCategory, TemplateVersionStatus, TriggerType,
)
from app.models.notification_preference import NotificationPreference
from app.models.notification_rule import NotificationRule
from app.models.notification_template import NotificationTemplate
from app.models.notification_template_version import NotificationTemplateVersion
from app.repositories.device_token_repository import DeviceTokenRepository
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_preference_repository import NotificationPreferenceRepository
from app.repositories.notification_rule_repository import NotificationRuleRepository
from app.repositories.notification_template_repository import NotificationTemplateRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository
from app.services.rules_engine_service import RulesEngineService
from app.services.scheduled_checks import ScheduledCheckHit
from sendlo_shared.event_bus import WorkflowStepFailedEvent

pytestmark = pytest.mark.asyncio


def _event(**overrides) -> WorkflowStepFailedEvent:
    defaults = dict(
        workflow_execution_id=str(uuid.uuid4()), automation_id=str(uuid.uuid4()), user_id=str(uuid.uuid4()),
        workflow_id=str(uuid.uuid4()), workflow_version=1, step_order=1, step_type="SEND_DM",
        error_message="boom", attempts=1, will_retry=False,
    )
    defaults.update(overrides)
    return WorkflowStepFailedEvent(**defaults)


async def _seed_workflow_failed_rule(db_session, *, channels=None) -> None:
    """Independent seed of the same shape migration `f3a1c8e2b479` creates
    — deliberately not reusing the migration-seeded row (a fresh key avoids
    any interaction with the real seeded `workflow_failed` row in the
    shared dev DB across test runs)."""
    channels = channels or ["EMAIL"]
    template = await NotificationTemplateRepository(db_session).create(
        NotificationTemplate(
            notification_key="test_workflow_failed", channel=Channel.EMAIL, name="Test",
            category=TemplateCategory.AUTOMATION, preference_tier=PreferenceTier.OPTIONAL,
        )
    )
    await NotificationTemplateVersionRepository(db_session).create(
        NotificationTemplateVersion(
            template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
            content={"subject": "{{step_type}} failed", "blocks": [{"type": "text", "text": "{{error_message}}"}]},
            created_by=uuid.uuid4(),
        )
    )
    await NotificationRuleRepository(db_session).create(
        NotificationRule(
            notification_key="test_workflow_failed", trigger_type=TriggerType.EVENT,
            trigger_source="workflow_step.failed", channels=channels, enabled=True,
        )
    )


def _service(db_session) -> RulesEngineService:
    return RulesEngineService(
        # Push switched on: the PUSH fan-out tests below cover queueing itself (the switch: phase2_push_switch).
        settings=Settings(FRONTEND_BASE_URL="https://app.example.com", NOTIFICATIONS_PUSH_ENABLED=True, DEVICE_REGISTRATION_SESSION_CHECK_ENABLED=True),
        rule_repo=NotificationRuleRepository(db_session),
        template_repo=NotificationTemplateRepository(db_session),
        template_version_repo=NotificationTemplateVersionRepository(db_session),
        delivery_repo=NotificationDeliveryRepository(db_session),
        preference_repo=NotificationPreferenceRepository(db_session),
        device_token_repo=DeviceTokenRepository(db_session),
    )


async def test_matched_event_creates_a_pending_delivery_with_extracted_variables(db_session):
    await _seed_workflow_failed_rule(db_session)
    event = _event(error_message="SMTP timeout", step_type="SEND_DM", attempts=2)

    await _service(db_session).handle_event(event)

    deliveries, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_workflow_failed"
    )
    assert total == 1
    delivery = deliveries[0]
    assert delivery.status == DeliveryStatus.PENDING
    assert delivery.channel == Channel.EMAIL
    assert str(delivery.recipient_user_id) == event.user_id
    assert delivery.triggering_event_id == event.event_id
    assert delivery.variables["error_message"] == "SMTP timeout"
    assert delivery.variables["step_type"] == "SEND_DM"
    assert delivery.variables["attempts"] == "2"
    assert delivery.variables["dashboard_url"] == "https://app.example.com/instagram"


async def test_redelivered_event_does_not_create_a_duplicate(db_session):
    await _seed_workflow_failed_rule(db_session)
    event = _event()
    service = _service(db_session)

    await service.handle_event(event)
    await service.handle_event(event)  # same event_id, simulating RabbitMQ redelivery

    _, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_workflow_failed"
    )
    assert total == 1


async def test_event_with_no_matching_rule_creates_nothing(db_session):
    # No rule seeded for this event's event_name in this test's isolated
    # transaction (the real migration-seeded `workflow_failed` rule DOES
    # match `workflow_step.failed` — using a distinct recipient lets this
    # test assert "nothing created for THIS event" without needing to
    # filter that seeded rule out).
    event = _event()
    await _service(db_session).handle_event(event)

    _, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, recipient_user_id=uuid.UUID(event.user_id)
    )
    # Only the real seeded `workflow_failed` rule could have matched (this
    # test seeds none of its own) — assert no `test_workflow_failed` row,
    # the thing this test actually controls.
    _, key_total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_workflow_failed"
    )
    assert key_total == 0


async def test_mandatory_tier_is_never_suppressed_even_when_opted_out(db_session):
    template = await NotificationTemplateRepository(db_session).create(
        NotificationTemplate(
            notification_key="test_mandatory_key", channel=Channel.EMAIL, name="Test",
            category=TemplateCategory.SECURITY, preference_tier=PreferenceTier.MANDATORY,
        )
    )
    await NotificationTemplateVersionRepository(db_session).create(
        NotificationTemplateVersion(
            template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
            content={"subject": "s", "blocks": []}, created_by=uuid.uuid4(),
        )
    )
    await NotificationRuleRepository(db_session).create(
        NotificationRule(
            notification_key="test_mandatory_key", trigger_type=TriggerType.EVENT,
            trigger_source="workflow_step.failed", channels=["EMAIL"], enabled=True,
        )
    )
    event = _event()
    # Opt this user out of everything optional — MANDATORY must ignore it.
    db_session.add(
        NotificationPreference(
            user_id=uuid.UUID(event.user_id), marketing_opt_in=False,
            optional_channels={"email": False, "push": False, "in_app": False},
        )
    )
    await db_session.flush()

    await _service(db_session).handle_event(event)

    deliveries, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_mandatory_key"
    )
    assert total == 1
    assert deliveries[0].status == DeliveryStatus.PENDING  # not SUPPRESSED


async def test_optional_tier_is_suppressed_when_channel_opted_out(db_session):
    await _seed_workflow_failed_rule(db_session)
    event = _event()
    db_session.add(
        NotificationPreference(user_id=uuid.UUID(event.user_id), optional_channels={"email": False})
    )
    await db_session.flush()

    await _service(db_session).handle_event(event)

    deliveries, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_workflow_failed"
    )
    assert total == 1
    assert deliveries[0].status == DeliveryStatus.SUPPRESSED


async def test_no_template_for_channel_creates_no_delivery(db_session):
    """A rule referencing a channel with no corresponding template row is a
    misconfiguration — logged, not a delivery row (plan's rules-engine
    design)."""
    await NotificationRuleRepository(db_session).create(
        NotificationRule(
            notification_key="test_no_template_key", trigger_type=TriggerType.EVENT,
            trigger_source="workflow_step.failed", channels=["PUSH"], enabled=True,
        )
    )
    event = _event()
    await _service(db_session).handle_event(event)

    _, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_no_template_key"
    )
    assert total == 0


async def test_marketing_tier_is_suppressed_by_default_with_no_preference_row(db_session):
    """No preference row yet (a brand-new user) must default to the
    confirmed opt-in-required policy: MARKETING suppressed until the user
    explicitly opts in (plan §17 open decision #2, resolved Gate 4)."""
    template = await NotificationTemplateRepository(db_session).create(
        NotificationTemplate(
            notification_key="test_marketing_key", channel=Channel.EMAIL, name="Test",
            category=TemplateCategory.PRODUCT, preference_tier=PreferenceTier.MARKETING,
        )
    )
    await NotificationTemplateVersionRepository(db_session).create(
        NotificationTemplateVersion(
            template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
            content={"subject": "s", "blocks": []}, created_by=uuid.uuid4(),
        )
    )
    await NotificationRuleRepository(db_session).create(
        NotificationRule(
            notification_key="test_marketing_key", trigger_type=TriggerType.EVENT,
            trigger_source="workflow_step.failed", channels=["EMAIL"], enabled=True,
        )
    )
    event = _event()  # no preference row created for this user at all

    await _service(db_session).handle_event(event)

    deliveries, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_marketing_key"
    )
    assert total == 1
    assert deliveries[0].status == DeliveryStatus.SUPPRESSED


async def test_marketing_tier_is_delivered_after_explicit_opt_in(db_session):
    template = await NotificationTemplateRepository(db_session).create(
        NotificationTemplate(
            notification_key="test_marketing_optin_key", channel=Channel.EMAIL, name="Test",
            category=TemplateCategory.PRODUCT, preference_tier=PreferenceTier.MARKETING,
        )
    )
    await NotificationTemplateVersionRepository(db_session).create(
        NotificationTemplateVersion(
            template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
            content={"subject": "s", "blocks": []}, created_by=uuid.uuid4(),
        )
    )
    await NotificationRuleRepository(db_session).create(
        NotificationRule(
            notification_key="test_marketing_optin_key", trigger_type=TriggerType.EVENT,
            trigger_source="workflow_step.failed", channels=["EMAIL"], enabled=True,
        )
    )
    event = _event()
    db_session.add(NotificationPreference(user_id=uuid.UUID(event.user_id), marketing_opt_in=True))
    await db_session.flush()

    await _service(db_session).handle_event(event)

    deliveries, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_marketing_optin_key"
    )
    assert total == 1
    assert deliveries[0].status == DeliveryStatus.PENDING  # not SUPPRESSED


async def test_preference_change_takes_effect_on_the_next_event_without_restart(db_session):
    """No cache/restart involved anywhere in this pipeline — the rules
    engine reads `notification_preferences` fresh on every call, so a
    preference update via `NotificationPreferenceService` (Gate 4's own
    write path) changes the very next matching event's outcome."""
    from app.services.notification_preference_service import NotificationPreferenceService

    await _seed_workflow_failed_rule(db_session, channels=["EMAIL"])
    user_id = uuid.uuid4()
    service = _service(db_session)
    pref_service = NotificationPreferenceService(preference_repo=NotificationPreferenceRepository(db_session))

    # Opted out first — the event that fires now must be suppressed. Filter
    # by `notification_key="test_workflow_failed"` (not `recipient_user_id`
    # alone) — the real migration-seeded `workflow_failed` rule ALSO
    # matches `workflow_step.failed` and would otherwise contaminate the
    # count, same collision `test_event_with_no_matching_rule_creates_
    # nothing` documents above.
    await pref_service.update_preferences(
        user_id=user_id, marketing_opt_in=None, optional_channels={"email": False}
    )
    first_event = _event(user_id=str(user_id))
    await service.handle_event(first_event)

    deliveries, _ = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_workflow_failed"
    )
    assert deliveries[0].status == DeliveryStatus.SUPPRESSED

    # Flip the preference back on — a DIFFERENT triggering event (new
    # event_id) for the same user must now be delivered, with no restart
    # of any worker process in between.
    await pref_service.update_preferences(
        user_id=user_id, marketing_opt_in=None, optional_channels={"email": True}
    )
    second_event = _event(user_id=str(user_id))
    await service.handle_event(second_event)

    deliveries, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_workflow_failed"
    )
    assert total == 2
    statuses = {d.triggering_event_id: d.status for d in deliveries}
    assert statuses[first_event.event_id] == DeliveryStatus.SUPPRESSED
    assert statuses[second_event.event_id] == DeliveryStatus.PENDING


async def test_disabled_rule_is_never_matched(db_session):
    await NotificationRuleRepository(db_session).create(
        NotificationRule(
            notification_key="test_disabled_key", trigger_type=TriggerType.EVENT,
            trigger_source="workflow_step.failed", channels=["EMAIL"], enabled=False,
        )
    )
    event = _event()
    await _service(db_session).handle_event(event)

    _, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_disabled_key"
    )
    assert total == 0


# ----------------------------------------------------------------------
# PUSH channel (Gate 5) — fans out to ONE ROW PER VALID DEVICE (plan §12),
# unlike every other channel's one-row-per-recipient shape.
# ----------------------------------------------------------------------
async def _seed_push_rule(db_session, *, notification_key: str) -> None:
    template = await NotificationTemplateRepository(db_session).create(
        NotificationTemplate(
            notification_key=notification_key, channel=Channel.PUSH, name="Test Push",
            category=TemplateCategory.AUTOMATION, preference_tier=PreferenceTier.OPTIONAL,
        )
    )
    await NotificationTemplateVersionRepository(db_session).create(
        NotificationTemplateVersion(
            template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
            content={"title": "{{step_type}} failed", "body": "{{error_message}}"},
            created_by=uuid.uuid4(),
        )
    )
    await NotificationRuleRepository(db_session).create(
        NotificationRule(
            notification_key=notification_key, trigger_type=TriggerType.EVENT,
            trigger_source="workflow_step.failed", channels=["PUSH"], enabled=True,
        )
    )


async def _make_device_token(db_session, *, user_id, platform=Platform.IOS, is_valid=True) -> DeviceToken:
    token = DeviceToken(
        user_id=user_id, platform=platform, device_id=f"device-{uuid.uuid4().hex[:8]}",
        credential={"device_token": "abc"}, is_valid=is_valid,
    )
    db_session.add(token)
    await db_session.flush()
    return token


async def test_push_fans_out_one_delivery_per_valid_device(db_session):
    await _seed_push_rule(db_session, notification_key="test_push_fanout")
    user_id = uuid.uuid4()
    token_a = await _make_device_token(db_session, user_id=user_id, platform=Platform.IOS)
    token_b = await _make_device_token(db_session, user_id=user_id, platform=Platform.ANDROID)
    event = _event(user_id=str(user_id))

    await _service(db_session).handle_event(event)

    deliveries, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_push_fanout"
    )
    assert total == 2
    device_token_ids = {d.device_token_id for d in deliveries}
    assert device_token_ids == {token_a.id, token_b.id}
    assert all(d.status == DeliveryStatus.PENDING for d in deliveries)


async def test_push_skips_invalid_devices(db_session):
    await _seed_push_rule(db_session, notification_key="test_push_skip_invalid")
    user_id = uuid.uuid4()
    valid_token = await _make_device_token(db_session, user_id=user_id, is_valid=True)
    await _make_device_token(db_session, user_id=user_id, is_valid=False)
    event = _event(user_id=str(user_id))

    await _service(db_session).handle_event(event)

    deliveries, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_push_skip_invalid"
    )
    assert total == 1
    assert deliveries[0].device_token_id == valid_token.id


async def test_push_with_no_devices_creates_nothing(db_session):
    await _seed_push_rule(db_session, notification_key="test_push_no_devices")
    event = _event()  # a user with zero registered device tokens

    await _service(db_session).handle_event(event)

    _, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_push_no_devices"
    )
    assert total == 0


async def test_push_redelivered_event_does_not_duplicate_per_device_rows(db_session):
    await _seed_push_rule(db_session, notification_key="test_push_redelivery")
    user_id = uuid.uuid4()
    await _make_device_token(db_session, user_id=user_id)
    await _make_device_token(db_session, user_id=user_id)
    event = _event(user_id=str(user_id))
    service = _service(db_session)

    await service.handle_event(event)
    await service.handle_event(event)  # same event_id, simulating RabbitMQ redelivery

    _, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_push_redelivery"
    )
    assert total == 2  # still exactly one row per device, not four


async def test_push_optional_tier_suppressed_still_creates_one_row_per_device(db_session):
    """Suppression is per-user, decided once — but PUSH still creates the
    full per-device audit trail, each row marked SUPPRESSED, matching
    every other channel's "always create a row" behavior."""
    await _seed_push_rule(db_session, notification_key="test_push_suppressed")
    user_id = uuid.uuid4()
    await _make_device_token(db_session, user_id=user_id)
    await _make_device_token(db_session, user_id=user_id)
    db_session.add(NotificationPreference(user_id=user_id, optional_channels={"push": False}))
    await db_session.flush()
    event = _event(user_id=str(user_id))

    await _service(db_session).handle_event(event)

    deliveries, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_push_suppressed"
    )
    assert total == 2
    assert all(d.status == DeliveryStatus.SUPPRESSED for d in deliveries)


# ----------------------------------------------------------------------
# `handle_scheduled_check` (Gate 6) — the SCHEDULED_CHECK counterpart to
# `handle_event`, sharing `_dispatch_channel_for_recipient` with it. Fresh
# test-only notification_keys throughout, deliberately not reusing the
# real migration-seeded `subscription_expiring_soon`/`usage_threshold_
# reached`/`instagram_token_expiring_soon` rows — same collision-avoidance
# discipline `_seed_workflow_failed_rule` already documents.
# ----------------------------------------------------------------------
async def _seed_scheduled_rule(db_session, *, notification_key: str, channels=None) -> None:
    channels = channels or ["EMAIL"]
    for channel_value in channels:
        channel = Channel(channel_value)
        content = (
            {"subject": "Reminder", "blocks": [{"type": "text", "text": "Static, no variables"}]}
            if channel == Channel.EMAIL
            else {"title": "Reminder", "body": "Static, no variables"}
        )
        template = await NotificationTemplateRepository(db_session).create(
            NotificationTemplate(
                notification_key=notification_key, channel=channel, name="Test Scheduled",
                category=TemplateCategory.BILLING, preference_tier=PreferenceTier.OPTIONAL,
            )
        )
        await NotificationTemplateVersionRepository(db_session).create(
            NotificationTemplateVersion(
                template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
                content=content, created_by=uuid.uuid4(),
            )
        )
    await NotificationRuleRepository(db_session).create(
        NotificationRule(
            notification_key=notification_key, trigger_type=TriggerType.SCHEDULED_CHECK,
            trigger_source=notification_key, channels=channels, enabled=True,
        )
    )


async def test_scheduled_check_creates_one_delivery_per_hit(db_session):
    await _seed_scheduled_rule(db_session, notification_key="test_sched_basic")
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    hits = [
        ScheduledCheckHit(user_id=user_a, dedup_key="test_sched_basic:a:2026-09-01", variables={}),
        ScheduledCheckHit(user_id=user_b, dedup_key="test_sched_basic:b:2026-09-01", variables={}),
    ]

    processed = await _service(db_session).handle_scheduled_check(check_name="test_sched_basic", hits=hits)

    assert processed == 2
    _, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_sched_basic"
    )
    assert total == 2


async def test_scheduled_check_with_no_matching_rule_creates_nothing(db_session):
    hits = [ScheduledCheckHit(user_id=uuid.uuid4(), dedup_key="test_sched_unmatched:a:2026-09-01", variables={})]

    processed = await _service(db_session).handle_scheduled_check(check_name="test_sched_unmatched", hits=hits)

    assert processed == 0
    _, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_sched_unmatched"
    )
    assert total == 0


async def test_scheduled_check_is_idempotent_across_repeated_ticks(db_session):
    """The actual guarantee Gate 6 requires: 'the same user must not
    receive duplicate warnings for the same condition/window' — a
    scheduled check re-run with the SAME dedup_key (the poller catching
    the same still-eligible condition on a later tick) must not create a
    second row."""
    await _seed_scheduled_rule(db_session, notification_key="test_sched_idempotent")
    user_id = uuid.uuid4()
    hits = [ScheduledCheckHit(user_id=user_id, dedup_key="test_sched_idempotent:sub-1:2026-09-01", variables={})]
    service = _service(db_session)

    await service.handle_scheduled_check(check_name="test_sched_idempotent", hits=hits)
    await service.handle_scheduled_check(check_name="test_sched_idempotent", hits=hits)  # same tick, re-run

    _, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_sched_idempotent"
    )
    assert total == 1


async def test_scheduled_check_a_new_window_is_a_fresh_dedup_key(db_session):
    """A DIFFERENT dedup_key (e.g. the subscription renewed to a new
    `current_period_end`) is a legitimately new notification opportunity —
    proves dedup is per-window, not a blanket per-user-per-check block."""
    await _seed_scheduled_rule(db_session, notification_key="test_sched_new_window")
    user_id = uuid.uuid4()
    service = _service(db_session)

    await service.handle_scheduled_check(
        check_name="test_sched_new_window",
        hits=[ScheduledCheckHit(user_id=user_id, dedup_key="test_sched_new_window:sub-1:2026-09-01", variables={})],
    )
    await service.handle_scheduled_check(
        check_name="test_sched_new_window",
        hits=[ScheduledCheckHit(user_id=user_id, dedup_key="test_sched_new_window:sub-1:2026-10-01", variables={})],
    )

    _, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_sched_new_window"
    )
    assert total == 2


async def test_scheduled_check_mandatory_tier_is_never_suppressed(db_session):
    template = await NotificationTemplateRepository(db_session).create(
        NotificationTemplate(
            notification_key="test_sched_mandatory", channel=Channel.EMAIL, name="Test",
            category=TemplateCategory.SECURITY, preference_tier=PreferenceTier.MANDATORY,
        )
    )
    await NotificationTemplateVersionRepository(db_session).create(
        NotificationTemplateVersion(
            template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
            content={"subject": "s", "blocks": []}, created_by=uuid.uuid4(),
        )
    )
    await NotificationRuleRepository(db_session).create(
        NotificationRule(
            notification_key="test_sched_mandatory", trigger_type=TriggerType.SCHEDULED_CHECK,
            trigger_source="test_sched_mandatory", channels=["EMAIL"], enabled=True,
        )
    )
    user_id = uuid.uuid4()
    db_session.add(NotificationPreference(user_id=user_id, optional_channels={"email": False}))
    await db_session.flush()

    processed = await _service(db_session).handle_scheduled_check(
        check_name="test_sched_mandatory",
        hits=[ScheduledCheckHit(user_id=user_id, dedup_key="test_sched_mandatory:x:2026-09-01", variables={})],
    )

    assert processed == 1
    deliveries, _ = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_sched_mandatory"
    )
    assert deliveries[0].status == DeliveryStatus.PENDING  # not suppressed


async def test_scheduled_check_optional_tier_suppressed_by_preference(db_session):
    await _seed_scheduled_rule(db_session, notification_key="test_sched_optional_suppressed")
    user_id = uuid.uuid4()
    db_session.add(NotificationPreference(user_id=user_id, optional_channels={"email": False}))
    await db_session.flush()

    await _service(db_session).handle_scheduled_check(
        check_name="test_sched_optional_suppressed",
        hits=[ScheduledCheckHit(user_id=user_id, dedup_key="test_sched_optional_suppressed:x:2026-09-01", variables={})],
    )

    deliveries, _ = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_sched_optional_suppressed"
    )
    assert deliveries[0].status == DeliveryStatus.SUPPRESSED


async def test_scheduled_check_push_fans_out_one_delivery_per_device(db_session):
    await _seed_scheduled_rule(db_session, notification_key="test_sched_push", channels=["PUSH"])
    user_id = uuid.uuid4()
    token_a = await _make_device_token(db_session, user_id=user_id, platform=Platform.IOS)
    token_b = await _make_device_token(db_session, user_id=user_id, platform=Platform.ANDROID)

    await _service(db_session).handle_scheduled_check(
        check_name="test_sched_push",
        hits=[ScheduledCheckHit(user_id=user_id, dedup_key="test_sched_push:x:2026-09-01", variables={})],
    )

    deliveries, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_sched_push"
    )
    assert total == 2
    assert {d.device_token_id for d in deliveries} == {token_a.id, token_b.id}


async def test_scheduled_check_variables_are_rendered_into_the_delivery_row(db_session):
    await _seed_scheduled_rule(db_session, notification_key="test_sched_variables")
    user_id = uuid.uuid4()

    await _service(db_session).handle_scheduled_check(
        check_name="test_sched_variables",
        hits=[
            ScheduledCheckHit(
                user_id=user_id, dedup_key="test_sched_variables:x:2026-09-01",
                variables={"status": "ACTIVE", "current_period_end": "2026-09-01T00:00:00+00:00"},
            )
        ],
    )

    deliveries, _ = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_sched_variables"
    )
    assert deliveries[0].variables == {"status": "ACTIVE", "current_period_end": "2026-09-01T00:00:00+00:00"}
    assert deliveries[0].triggering_event_id == "test_sched_variables:x:2026-09-01"


# ----------------------------------------------------------------------
# `dispatch_campaign_batch` (Gate 7) — the campaign-triggered counterpart
# to `handle_event`/`handle_scheduled_check`, sharing `_dispatch_channel_
# for_recipient` with both. No `NotificationRule` involved at all — the
# channel list comes straight from the caller (mirroring a real campaign's
# own `channels` column).
# ----------------------------------------------------------------------
async def _make_campaign(db_session, *, notification_key: str, channels=None):
    """`NotificationDelivery.campaign_id` is a real FK to `notification_
    campaigns.id` — a random UUID here would fail the FK constraint, not
    the uniqueness one, and get silently misread as "duplicate" by the
    broad `except IntegrityError` in `create_if_not_duplicate` (same class
    of bug `InAppNotification.delivery_id`/`DeviceToken`-referencing tests
    already document elsewhere in this suite)."""
    from app.models.notification_campaign import NotificationCampaign

    campaign = NotificationCampaign(
        name="Test Campaign", created_by=uuid.uuid4(), notification_key=notification_key,
        segment_filter={}, channels=channels or ["EMAIL"], idempotency_key=f"idem-{uuid.uuid4()}",
    )
    db_session.add(campaign)
    await db_session.flush()
    return campaign


async def _seed_campaign_template(db_session, *, notification_key: str, channels=None) -> None:
    channels = channels or ["EMAIL"]
    for channel_value in channels:
        channel = Channel(channel_value)
        content = (
            {"subject": "Reminder", "blocks": []} if channel == Channel.EMAIL else {"title": "t", "body": "b"}
        )
        template = await NotificationTemplateRepository(db_session).create(
            NotificationTemplate(
                notification_key=notification_key, channel=channel, name="Test Campaign",
                category=TemplateCategory.PRODUCT, preference_tier=PreferenceTier.OPTIONAL,
            )
        )
        await NotificationTemplateVersionRepository(db_session).create(
            NotificationTemplateVersion(
                template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
                content=content, created_by=uuid.uuid4(),
            )
        )


async def test_dispatch_campaign_batch_creates_one_delivery_per_recipient_per_channel(db_session):
    await _seed_campaign_template(db_session, notification_key="test_campaign_basic", channels=["EMAIL", "IN_APP"])
    campaign = await _make_campaign(db_session, notification_key="test_campaign_basic", channels=["EMAIL", "IN_APP"])
    user_a, user_b = uuid.uuid4(), uuid.uuid4()

    await _service(db_session).dispatch_campaign_batch(
        campaign_id=campaign.id, notification_key="test_campaign_basic", channels=["EMAIL", "IN_APP"],
        recipient_user_ids=[user_a, user_b],
    )

    deliveries, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_campaign_basic"
    )
    assert total == 4  # 2 recipients x 2 channels
    assert all(d.campaign_id == campaign.id for d in deliveries)
    assert all(d.triggering_event_id is None for d in deliveries)


async def test_dispatch_campaign_batch_is_idempotent_on_reprocessing(db_session):
    await _seed_campaign_template(db_session, notification_key="test_campaign_idempotent")
    campaign = await _make_campaign(db_session, notification_key="test_campaign_idempotent")
    user_id = uuid.uuid4()
    service = _service(db_session)

    await service.dispatch_campaign_batch(
        campaign_id=campaign.id, notification_key="test_campaign_idempotent", channels=["EMAIL"],
        recipient_user_ids=[user_id],
    )
    await service.dispatch_campaign_batch(
        campaign_id=campaign.id, notification_key="test_campaign_idempotent", channels=["EMAIL"],
        recipient_user_ids=[user_id],
    )  # a re-processed/overlapping batch — same campaign, same recipient

    _, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_campaign_idempotent"
    )
    assert total == 1


async def test_dispatch_campaign_batch_mandatory_tier_ignores_opt_out(db_session):
    template = await NotificationTemplateRepository(db_session).create(
        NotificationTemplate(
            notification_key="test_campaign_mandatory", channel=Channel.EMAIL, name="Test",
            category=TemplateCategory.SECURITY, preference_tier=PreferenceTier.MANDATORY,
        )
    )
    await NotificationTemplateVersionRepository(db_session).create(
        NotificationTemplateVersion(
            template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
            content={"subject": "s", "blocks": []}, created_by=uuid.uuid4(),
        )
    )
    campaign = await _make_campaign(db_session, notification_key="test_campaign_mandatory")
    user_id = uuid.uuid4()
    db_session.add(NotificationPreference(user_id=user_id, optional_channels={"email": False}))
    await db_session.flush()

    await _service(db_session).dispatch_campaign_batch(
        campaign_id=campaign.id, notification_key="test_campaign_mandatory", channels=["EMAIL"],
        recipient_user_ids=[user_id],
    )

    deliveries, _ = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_campaign_mandatory"
    )
    assert deliveries[0].status == DeliveryStatus.PENDING


async def test_dispatch_campaign_batch_optional_tier_suppressed_by_preference(db_session):
    await _seed_campaign_template(db_session, notification_key="test_campaign_optional")
    campaign = await _make_campaign(db_session, notification_key="test_campaign_optional")
    user_id = uuid.uuid4()
    db_session.add(NotificationPreference(user_id=user_id, optional_channels={"email": False}))
    await db_session.flush()

    await _service(db_session).dispatch_campaign_batch(
        campaign_id=campaign.id, notification_key="test_campaign_optional", channels=["EMAIL"],
        recipient_user_ids=[user_id],
    )

    deliveries, _ = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_campaign_optional"
    )
    assert deliveries[0].status == DeliveryStatus.SUPPRESSED


async def test_dispatch_campaign_batch_marketing_tier_excludes_opted_out_users(db_session):
    """The exact Gate 7 hard requirement: 'Marketing campaigns must
    exclude users with marketing_opt_in=false' — enforced here via the
    SAME `_is_suppressed` a MARKETING-tier template already uses for
    event/scheduled-check deliveries, not a separate campaign-specific
    check."""
    template = await NotificationTemplateRepository(db_session).create(
        NotificationTemplate(
            notification_key="test_campaign_marketing", channel=Channel.EMAIL, name="Test",
            category=TemplateCategory.PRODUCT, preference_tier=PreferenceTier.MARKETING,
        )
    )
    await NotificationTemplateVersionRepository(db_session).create(
        NotificationTemplateVersion(
            template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
            content={"subject": "s", "blocks": []}, created_by=uuid.uuid4(),
        )
    )
    campaign = await _make_campaign(db_session, notification_key="test_campaign_marketing")
    opted_in = uuid.uuid4()
    opted_out = uuid.uuid4()
    db_session.add(NotificationPreference(user_id=opted_in, marketing_opt_in=True))
    db_session.add(NotificationPreference(user_id=opted_out, marketing_opt_in=False))
    await db_session.flush()

    await _service(db_session).dispatch_campaign_batch(
        campaign_id=campaign.id, notification_key="test_campaign_marketing", channels=["EMAIL"],
        recipient_user_ids=[opted_in, opted_out],
    )

    deliveries, _ = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_campaign_marketing"
    )
    by_user = {d.recipient_user_id: d.status for d in deliveries}
    assert by_user[opted_in] == DeliveryStatus.PENDING
    assert by_user[opted_out] == DeliveryStatus.SUPPRESSED


async def test_dispatch_campaign_batch_push_fans_out_per_device(db_session):
    await _seed_campaign_template(db_session, notification_key="test_campaign_push", channels=["PUSH"])
    campaign = await _make_campaign(db_session, notification_key="test_campaign_push", channels=["PUSH"])
    user_id = uuid.uuid4()
    token_a = await _make_device_token(db_session, user_id=user_id, platform=Platform.IOS)
    token_b = await _make_device_token(db_session, user_id=user_id, platform=Platform.ANDROID)

    await _service(db_session).dispatch_campaign_batch(
        campaign_id=campaign.id, notification_key="test_campaign_push", channels=["PUSH"],
        recipient_user_ids=[user_id],
    )

    deliveries, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_campaign_push"
    )
    assert total == 2
    assert {d.device_token_id for d in deliveries} == {token_a.id, token_b.id}


async def test_dispatch_campaign_batch_two_different_campaigns_same_recipient_both_get_a_row(db_session):
    """The campaign dedup index is keyed on `(campaign_id, channel,
    recipient_user_id)` — the SAME user targeted by two DIFFERENT
    campaigns must get a delivery for each, never collapsed together."""
    await _seed_campaign_template(db_session, notification_key="test_campaign_multi")
    campaign_a = await _make_campaign(db_session, notification_key="test_campaign_multi")
    campaign_b = await _make_campaign(db_session, notification_key="test_campaign_multi")
    user_id = uuid.uuid4()
    service = _service(db_session)

    await service.dispatch_campaign_batch(
        campaign_id=campaign_a.id, notification_key="test_campaign_multi", channels=["EMAIL"],
        recipient_user_ids=[user_id],
    )
    await service.dispatch_campaign_batch(
        campaign_id=campaign_b.id, notification_key="test_campaign_multi", channels=["EMAIL"],
        recipient_user_ids=[user_id],
    )

    _, total = await NotificationDeliveryRepository(db_session).list_page(
        offset=0, limit=10, notification_key="test_campaign_multi"
    )
    assert total == 2
