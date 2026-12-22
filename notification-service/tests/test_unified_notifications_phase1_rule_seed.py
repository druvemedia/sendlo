"""Unified Notifications Phase 1 — the seed of migration `d3e8b1f5a7c4` leaves every rule DISABLED.

Runs against the migrated schema exactly as the migration left it (the conftest `db_session`, no
rule enabled by the test), and re-runs the migration's own `seed_templates_and_rules` inside the
test's rolled-back transaction. Proves: all 17 seeded rules are disabled, with their pinned ids and
mappings; with them disabled no event creates a delivery; re-running the seed enables nothing,
duplicates nothing and keeps an administrator's rule state.
"""

import importlib.util
import uuid
from pathlib import Path

import pytest
from sqlalchemy import delete, func, select, update

from app.models.enums import TriggerType
from app.models.notification_delivery import NotificationDelivery
from app.models.notification_rule import NotificationRule
from app.models.notification_template import NotificationTemplate
from app.models.notification_template_version import NotificationTemplateVersion
from tests.test_unified_notifications_phase1_events import _samples, _service

pytestmark = pytest.mark.asyncio

_MIGRATION = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "d3e8b1f5a7c4_unified_notifications_phase1_events.py"
_spec = importlib.util.spec_from_file_location("phase1_migration_seed", _MIGRATION)
phase1_migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(phase1_migration)

# (notification_key, rule id, trigger_source, condition, channels) — pinned: a change here is a change
# to rows already seeded in some database, so it must be deliberate.
EXPECTED_RULES = [
    ("gmb_review_received", "dc363417-3445-59bb-8972-3704c799cc24", "gmb.review.discovered", None, ["IN_APP", "PUSH"]),
    ("gmb_reply_published", "d799f75d-3f7a-51a3-9276-1cb82112279e", "gmb.reply.published", {"origin": "AUTOMATION"},
     ["IN_APP", "PUSH"]),
    ("gmb_post_published", "33d3e01b-93f5-5d30-a169-7147d746445c", "gmb.post.published", None, ["IN_APP", "PUSH"]),
    ("gmb_post_failed", "8ead5be8-c644-54a0-a7c7-59d8d4b51608", "gmb.post.failed", None, ["IN_APP", "PUSH", "EMAIL"]),
    ("gmb_connection_lost", "4f944bf5-4160-546f-8157-cb2a74a52563", "gmb.status.changed", None,
     ["IN_APP", "PUSH", "EMAIL"]),
    ("instagram_connected", "1b187b9c-b979-5434-b6dc-bfd20a7aa238", "instagram_account.connected", None, ["IN_APP"]),
    ("instagram_connection_lost", "da2f950a-8f88-5320-8424-b4e62dafe864", "instagram_status.changed",
     {"reason": "token_refresh_failed"}, ["IN_APP", "PUSH", "EMAIL"]),
    ("instagram_disconnected", "56ebd0d1-2cc8-5074-a052-050cc77e5f46", "instagram_status.changed",
     {"reason": "user_disconnected"}, ["IN_APP"]),
    ("account_security_alert", "9f44c711-79f8-51e3-b6ca-3f4cbbda31d8", "auth.security_event",
     {"action": ["PHONE_CHANGED", "EMAIL_CHANGED", "SESSIONS_REVOKED", "GOOGLE_LINKED", "GOOGLE_UNLINKED"]},
     ["IN_APP", "PUSH"]),
    ("payment_succeeded", "1be59f62-f6b7-587e-85ef-416f69fc493c", "payment.succeeded", None, ["IN_APP"]),
    ("payment_failed", "0949ef7c-9446-5c05-8c91-c792d47e9e38", "payment.failed", None, ["IN_APP"]),
    ("payment_refunded", "4826961c-5b39-5124-a66d-c3db7879603f", "payment.refunded", None, ["IN_APP", "EMAIL"]),
    ("subscription_activated", "61c5a17c-a742-59fd-bffc-0e2de725c750", "subscription.activated", None, ["IN_APP"]),
    ("subscription_renewed", "1ab19441-17dc-552c-bf82-40e0c5922e78", "subscription.renewed", None, ["IN_APP"]),
    ("subscription_cancelled", "af2d3869-16f0-58ec-acac-0917c5573130", "subscription.cancelled", None,
     ["IN_APP", "EMAIL"]),
    ("subscription_expired", "dabe004a-2d55-5bb7-9d50-6ad14f39ca5f", "subscription.expired", None,
     ["IN_APP", "EMAIL", "PUSH"]),
    ("trial_started", "936ba43d-75f2-56aa-9fc9-f382f30a083c", "trial.started", None, ["IN_APP"]),
]
RULE_IDS = [uuid.UUID(rule_id) for _k, rule_id, *_ in EXPECTED_RULES]
TEMPLATE_IDS = [
    uuid.UUID(phase1_migration.template_id(key, channel))
    for key, _s, _c, _cat, channels in phase1_migration.SPECS
    for channel, _tier, _content in channels
]


async def _rules(session) -> dict[uuid.UUID, NotificationRule]:
    rows = (
        await session.execute(
            select(NotificationRule).where(NotificationRule.id.in_(RULE_IDS)).execution_options(populate_existing=True)
        )
    ).scalars().all()
    return {row.id: row for row in rows}


async def _reseed(session) -> None:
    """Runs the migration's own seed step again, in this test's transaction."""
    connection = await session.connection()
    await connection.run_sync(phase1_migration.seed_templates_and_rules)


async def _rule_count(session, key: str, source: str) -> int:
    return await session.scalar(
        select(func.count()).select_from(NotificationRule).where(
            NotificationRule.notification_key == key, NotificationRule.trigger_source == source
        )
    )


async def _template_count(session) -> int:
    return await session.scalar(
        select(func.count()).select_from(NotificationTemplate).where(NotificationTemplate.id.in_(TEMPLATE_IDS))
    )


def _assert_seeded_mapping(rule: NotificationRule, expected) -> None:
    key, _rule_id, source, condition, channels = expected
    assert rule.notification_key == key
    assert rule.trigger_type == TriggerType.EVENT
    assert rule.trigger_source == source
    assert rule.condition == condition
    assert rule.channels == channels


def test_rule_ids_and_mappings_in_the_migration_are_unchanged():
    specs = [(key, source, condition, [c for c, _t, _content in channels])
             for key, source, condition, _cat, channels in phase1_migration.SPECS]
    assert specs == [(key, source, condition, channels) for key, _id, source, condition, channels in EXPECTED_RULES]
    for key, rule_id, *_ in EXPECTED_RULES:
        assert phase1_migration.rule_id(key) == rule_id
    assert len(EXPECTED_RULES) == 17 and len(TEMPLATE_IDS) == 31


async def test_all_17_seeded_rules_are_disabled_with_their_ids_and_mappings(db_session):
    rules = await _rules(db_session)
    assert len(rules) == 17
    for expected in EXPECTED_RULES:
        rule = rules[uuid.UUID(expected[1])]
        assert rule.enabled is False, rule.notification_key
        _assert_seeded_mapping(rule, expected)
    assert await _template_count(db_session) == 31


async def test_with_the_seeded_rules_disabled_no_event_creates_a_delivery(db_session):
    user_id = uuid.uuid4()
    service = _service(db_session)
    for event in _samples(user_id).values():
        await service.handle_event(event)
    assert await db_session.scalar(
        select(func.count()).select_from(NotificationDelivery).where(NotificationDelivery.recipient_user_id == user_id)
    ) == 0


async def test_rerunning_the_seed_enables_nothing_and_duplicates_nothing(db_session):
    await _reseed(db_session)
    await _reseed(db_session)

    rules = await _rules(db_session)
    assert len(rules) == 17 and all(rule.enabled is False for rule in rules.values())
    for key, _id, source, *_ in EXPECTED_RULES:
        assert await _rule_count(db_session, key, source) == 1
    assert await _template_count(db_session) == 31


async def test_rerunning_the_seed_keeps_an_administrators_rule_state(db_session):
    enabled_id, edited_id = RULE_IDS[0], RULE_IDS[8]  # gmb_review_received, account_security_alert
    await db_session.execute(update(NotificationRule).where(NotificationRule.id == enabled_id).values(enabled=True))
    await db_session.execute(
        update(NotificationRule).where(NotificationRule.id == edited_id)
        .values(enabled=True, channels=["IN_APP"], condition={"action": ["PHONE_CHANGED"]})
    )

    await _reseed(db_session)

    rules = await _rules(db_session)
    assert rules[enabled_id].enabled is True
    assert (rules[edited_id].enabled, rules[edited_id].channels, rules[edited_id].condition) == (
        True, ["IN_APP"], {"action": ["PHONE_CHANGED"]},
    )
    others = [rule for rule_id, rule in rules.items() if rule_id not in (enabled_id, edited_id)]
    assert len(others) == 15 and all(rule.enabled is False for rule in others)


async def test_an_administrators_own_rule_for_a_key_is_not_joined_by_the_seeded_one(db_session):
    key, seeded_id, source, condition, channels = EXPECTED_RULES[10]  # payment_failed
    await db_session.execute(delete(NotificationRule).where(NotificationRule.id == uuid.UUID(seeded_id)))
    own = NotificationRule(
        notification_key=key, trigger_type=TriggerType.EVENT, trigger_source=source, condition=condition,
        channels=channels, enabled=True,
    )
    db_session.add(own)
    await db_session.flush()

    await _reseed(db_session)

    assert await _rule_count(db_session, key, source) == 1
    assert uuid.UUID(seeded_id) not in await _rules(db_session)
    kept = await db_session.scalar(
        select(NotificationRule).where(NotificationRule.id == own.id).execution_options(populate_existing=True)
    )
    assert kept.enabled is True


async def test_a_seed_into_a_schema_without_the_phase1_rows_inserts_every_rule_disabled(db_session):
    await db_session.execute(delete(NotificationRule).where(NotificationRule.id.in_(RULE_IDS)))
    await db_session.execute(
        delete(NotificationTemplateVersion).where(NotificationTemplateVersion.template_id.in_(TEMPLATE_IDS))
    )
    await db_session.execute(delete(NotificationTemplate).where(NotificationTemplate.id.in_(TEMPLATE_IDS)))
    assert await _rules(db_session) == {} and await _template_count(db_session) == 0

    await _reseed(db_session)

    rules = await _rules(db_session)
    assert len(rules) == 17
    for expected in EXPECTED_RULES:
        rule = rules[uuid.UUID(expected[1])]
        assert rule.enabled is False
        _assert_seeded_mapping(rule, expected)
    assert await _template_count(db_session) == 31
