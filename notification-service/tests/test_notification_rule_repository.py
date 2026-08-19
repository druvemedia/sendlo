"""Integration tests for `NotificationRuleRepository`'s Gate 8 additions —
`trigger_type`/`enabled` filters on `list_page` (the "Scheduled
notifications" admin view is just this list filtered to `trigger_type=
SCHEDULED_CHECK`) and `count_by_trigger_type` (the dashboard rule-mix
breakdown)."""

import uuid

import pytest

from app.models.enums import TriggerType
from app.models.notification_rule import NotificationRule
from app.repositories.notification_rule_repository import NotificationRuleRepository

pytestmark = pytest.mark.asyncio


def _rule(**overrides) -> NotificationRule:
    defaults = dict(
        notification_key=f"gate8-rule-{uuid.uuid4().hex[:8]}", trigger_type=TriggerType.EVENT,
        trigger_source="workflow_step.failed", channels=["EMAIL"], enabled=True,
    )
    defaults.update(overrides)
    return NotificationRule(**defaults)


async def test_list_page_filters_by_trigger_type(db_session):
    repo = NotificationRuleRepository(db_session)
    event_rule = await repo.create(_rule(trigger_type=TriggerType.EVENT))
    scheduled_rule = await repo.create(
        _rule(trigger_type=TriggerType.SCHEDULED_CHECK, trigger_source="subscription_expiring_soon")
    )

    items, _ = await repo.list_page(offset=0, limit=1000, trigger_type=TriggerType.SCHEDULED_CHECK)
    ids = {r.id for r in items}

    assert scheduled_rule.id in ids
    assert event_rule.id not in ids


async def test_list_page_filters_by_enabled(db_session):
    repo = NotificationRuleRepository(db_session)
    enabled_rule = await repo.create(_rule(enabled=True))
    disabled_rule = await repo.create(_rule(enabled=False))

    items, _ = await repo.list_page(offset=0, limit=1000, enabled=False)
    ids = {r.id for r in items}

    assert disabled_rule.id in ids
    assert enabled_rule.id not in ids


async def test_list_page_with_no_filters_is_unaffected(db_session):
    """Existing callers pass neither `trigger_type` nor `enabled` and must
    see unchanged behavior — both new params are additive."""
    repo = NotificationRuleRepository(db_session)
    rule = await repo.create(_rule())

    items, total = await repo.list_page(offset=0, limit=1000)

    assert rule.id in {r.id for r in items}
    assert total >= 1


async def test_count_by_trigger_type_includes_every_enum_value_and_reflects_created_rows(db_session):
    """Delta-asserted — table-wide, shared dev DB, same convention as
    `SubscriptionRepository.count_by_status`'s own test."""
    repo = NotificationRuleRepository(db_session)

    before = await repo.count_by_trigger_type()
    assert set(before.keys()) == {t.value for t in TriggerType}

    await repo.create(_rule(trigger_type=TriggerType.EVENT))
    await repo.create(_rule(trigger_type=TriggerType.EVENT))
    await repo.create(_rule(trigger_type=TriggerType.SCHEDULED_CHECK, trigger_source="usage_threshold_reached"))

    after = await repo.count_by_trigger_type()
    assert after["EVENT"] - before["EVENT"] == 2
    assert after["SCHEDULED_CHECK"] - before["SCHEDULED_CHECK"] == 1
