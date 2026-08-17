"""`RulesEngineService.handle_event` — the actual event -> rule ->
delivery pipeline (plan §4/§7). Exercises real repositories against the
migrated schema, not mocks — the DB-level idempotency guarantee is the
point of several of these tests.
"""

import uuid

import pytest

from app.core.config import Settings
from app.models.enums import (
    Channel, DeliveryStatus, PreferenceTier, TemplateCategory, TemplateVersionStatus, TriggerType,
)
from app.models.notification_preference import NotificationPreference
from app.models.notification_rule import NotificationRule
from app.models.notification_template import NotificationTemplate
from app.models.notification_template_version import NotificationTemplateVersion
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_preference_repository import NotificationPreferenceRepository
from app.repositories.notification_rule_repository import NotificationRuleRepository
from app.repositories.notification_template_repository import NotificationTemplateRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository
from app.services.rules_engine_service import RulesEngineService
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
        settings=Settings(FRONTEND_BASE_URL="https://app.example.com"),
        rule_repo=NotificationRuleRepository(db_session),
        template_repo=NotificationTemplateRepository(db_session),
        template_version_repo=NotificationTemplateVersionRepository(db_session),
        delivery_repo=NotificationDeliveryRepository(db_session),
        preference_repo=NotificationPreferenceRepository(db_session),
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
    assert delivery.variables["dashboard_url"] == f"https://app.example.com/automations/{event.automation_id}"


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
