"""H1 / M-1 (2026-11-25): once the account deletion's notification-service step
has purged a user, nothing creates a notification row for them again — not an
event delivered late, retried or replayed from the dead-letter queue, not an
event published by a LATER deletion step (`payment-service:subscription-cancel`
publishes `subscription.cancelled`), not a scheduled check, and not a delivery
that was already loaded by the dispatcher when the purge ran.

`notification.purged_subjects` (`sendlo_shared.purged_subjects`) holds a one-way
hash of the purged user id, written in the purge's transaction under the
subject's EXCLUSIVE advisory lock. The rules engine's single creation point
(`_dispatch_channel_for_recipient`) and the dispatcher (`_dispatch_one`) check it
under a SHARED lock in the same transaction as their writes.

Today only `workflow_step.failed` has a variable extractor, so that is the live
event path. Payment / subscription events are routed to the consumer but no
extractor exists yet; the tests register one for `subscription.cancelled` and
`payment.succeeded` (monkeypatched) to prove the guard holds the moment such a
rule is added. Real Postgres.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select

import app.services.rules_engine_service as rules_module
from app.core.config import Settings
from app.db.session import database
from app.models.enums import (
    Channel,
    DeliveryStatus,
    PreferenceTier,
    TemplateCategory,
    TemplateVersionStatus,
    TriggerType,
)
from app.models.in_app_notification import InAppNotification
from app.models.notification_delivery import NotificationDelivery
from app.models.notification_rule import NotificationRule
from app.models.notification_template import NotificationTemplate
from app.models.notification_template_version import NotificationTemplateVersion
from app.models.purged_subject import PurgedSubject
from app.providers.in_app import DatabaseInAppProvider
from app.repositories.device_token_repository import DeviceTokenRepository
from app.repositories.in_app_notification_repository import InAppNotificationRepository
from app.repositories.notification_campaign_repository import NotificationCampaignRepository
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_preference_repository import NotificationPreferenceRepository
from app.repositories.notification_rule_repository import NotificationRuleRepository
from app.repositories.notification_template_repository import NotificationTemplateRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository
from app.repositories.purged_subject_repository import PurgedSubjectRepository
from app.services.admin_purge_service import AdminPurgeService
from app.services.delivery_dispatch_service import DeliveryDispatchService
from app.services.rules_engine_service import RulesEngineService
from app.services.scheduled_checks import ScheduledCheckHit
from sendlo_shared.event_bus import PaymentSucceededEvent, SubscriptionCancelledEvent, WorkflowStepFailedEvent
from sendlo_shared.purged_subjects import subject_hash

pytestmark = pytest.mark.asyncio


# ----------------------------------------------------------------------------------------------- helpers
def _settings() -> Settings:
    return Settings(FRONTEND_BASE_URL="https://app.example.com")


def _rules(session) -> RulesEngineService:
    return RulesEngineService(
        settings=_settings(), rule_repo=NotificationRuleRepository(session),
        template_repo=NotificationTemplateRepository(session),
        template_version_repo=NotificationTemplateVersionRepository(session),
        delivery_repo=NotificationDeliveryRepository(session), preference_repo=NotificationPreferenceRepository(session),
        device_token_repo=DeviceTokenRepository(session))


def _purge_service(session) -> AdminPurgeService:
    return AdminPurgeService(
        preference_repo=NotificationPreferenceRepository(session), device_token_repo=DeviceTokenRepository(session),
        in_app_repo=InAppNotificationRepository(session), delivery_repo=NotificationDeliveryRepository(session),
        campaign_repo=NotificationCampaignRepository(session))


async def _seed_rule(session, *, trigger_source: str, trigger_type=TriggerType.EVENT, channel=Channel.IN_APP) -> str:
    key = f"h1_{uuid.uuid4().hex[:12]}"
    template = await NotificationTemplateRepository(session).create(NotificationTemplate(
        notification_key=key, channel=channel, name="H1", category=TemplateCategory.AUTOMATION,
        preference_tier=PreferenceTier.MANDATORY))
    await NotificationTemplateVersionRepository(session).create(NotificationTemplateVersion(
        template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
        content={"title": "Hi", "body": "x", "subject": "Hi", "blocks": [{"type": "text", "text": "x"}]},
        created_by=uuid.uuid4()))
    await NotificationRuleRepository(session).create(NotificationRule(
        notification_key=key, trigger_type=trigger_type, trigger_source=trigger_source,
        channels=[channel.value], enabled=True))
    return key


async def _deliveries(session, user_id: uuid.UUID, key: str | None = None) -> int:
    """Deliveries for `user_id` — from EVERY rule (other rules for the same trigger exist in the shared test
    database, e.g. the migration-seeded `workflow_failed`), or only from rule `key`."""
    stmt = select(func.count()).select_from(NotificationDelivery).where(NotificationDelivery.recipient_user_id == user_id)
    if key is not None:
        stmt = stmt.where(NotificationDelivery.notification_key == key)
    return await session.scalar(stmt)


def _workflow_failed(user_id: uuid.UUID) -> WorkflowStepFailedEvent:
    return WorkflowStepFailedEvent(
        workflow_execution_id=str(uuid.uuid4()), automation_id=str(uuid.uuid4()), user_id=str(user_id),
        workflow_id=str(uuid.uuid4()), workflow_version=1, step_order=1, step_type="SEND_DM",
        error_message="boom", attempts=1, will_retry=False)


@pytest.fixture
def billing_extractors(monkeypatch):
    """A rule for these billing events would need an extractor; none exists today — register one for the test."""
    monkeypatch.setitem(rules_module._VARIABLE_EXTRACTORS, "subscription.cancelled", lambda e, s: {"plan": "Pro"})
    monkeypatch.setitem(rules_module._VARIABLE_EXTRACTORS, "payment.succeeded", lambda e, s: {"amount": "1999"})


def _cancelled(user_id: uuid.UUID) -> SubscriptionCancelledEvent:
    from datetime import datetime, timezone

    return SubscriptionCancelledEvent(
        user_id=str(user_id), subscription_id=str(uuid.uuid4()), plan_id=str(uuid.uuid4()),
        cancelled_at=datetime.now(timezone.utc), cancel_at_period_end=False, previous_status="ACTIVE",
        plan_name="Pro", billing_interval="MONTHLY", amount=199900, currency="INR", renewal_mode="AUTO")


def _paid(user_id: uuid.UUID) -> PaymentSucceededEvent:
    return PaymentSucceededEvent(
        user_id=str(user_id), payment_id=str(uuid.uuid4()), plan_id=str(uuid.uuid4()), amount=199900, currency="INR",
        provider_payment_id=f"pay_{uuid.uuid4().hex[:10]}", subscription_id=None)


# ----------------------------------------------------------------------------------------------- the event path
async def test_a_late_workflow_event_creates_no_delivery_after_the_purge(db_session):
    user_id = uuid.uuid4()
    await _seed_rule(db_session, trigger_source="workflow_step.failed")

    result = await _purge_service(db_session).purge_user(user_id)
    await _rules(db_session).handle_event(_workflow_failed(user_id))

    assert result["purged_subject_tombstone_new"] == 1
    assert await _deliveries(db_session, user_id) == 0


async def test_the_deletions_own_subscription_cancelled_and_a_late_payment_create_nothing(db_session, billing_extractors):
    """`payment-service:subscription-cancel` runs AFTER the notification step and publishes `subscription.cancelled`;
    a checkout already open in the browser can still publish `payment.succeeded` later."""
    purged, active = uuid.uuid4(), uuid.uuid4()
    cancelled_key = await _seed_rule(db_session, trigger_source="subscription.cancelled")
    paid_key = await _seed_rule(db_session, trigger_source="payment.succeeded")
    await _purge_service(db_session).purge_user(purged)

    for event in (_cancelled(purged), _paid(purged), _cancelled(active), _paid(active)):
        await _rules(db_session).handle_event(event)

    assert await _deliveries(db_session, purged) == 0  # every rule, the Phase 1 seeded ones included
    # The same rules still fire for an active user (counted per rule: Phase 1 also seeds rules for these events).
    assert await _deliveries(db_session, active, cancelled_key) == 1
    assert await _deliveries(db_session, active, paid_key) == 1


async def test_a_retried_or_dead_letter_replayed_event_does_not_bring_a_delivery_back(db_session):
    user_id = uuid.uuid4()
    key = await _seed_rule(db_session, trigger_source="workflow_step.failed")
    event = _workflow_failed(user_id)
    await _rules(db_session).handle_event(event)
    await _rules(db_session).handle_event(event)  # an ordinary redelivery before the deletion stays idempotent
    assert await _deliveries(db_session, user_id, key) == 1

    await _purge_service(db_session).purge_user(user_id)
    for _ in range(3):  # replayed from the DLQ, possibly several times
        await _rules(db_session).handle_event(event)

    assert await _deliveries(db_session, user_id) == 0


async def test_a_scheduled_check_creates_nothing_for_a_purged_user(db_session):
    purged, active = uuid.uuid4(), uuid.uuid4()
    await _seed_rule(db_session, trigger_source="h1_check", trigger_type=TriggerType.SCHEDULED_CHECK)
    await _purge_service(db_session).purge_user(purged)

    await _rules(db_session).handle_scheduled_check(check_name="h1_check", hits=[
        ScheduledCheckHit(user_id=purged, dedup_key=str(uuid.uuid4()), variables={}),
        ScheduledCheckHit(user_id=active, dedup_key=str(uuid.uuid4()), variables={})])

    assert await _deliveries(db_session, purged) == 0 and await _deliveries(db_session, active) == 1


async def test_active_and_re_registered_identities_are_unaffected(db_session):
    """D6: a re-registered person always gets a NEW user id — so a new hash, and normal notifications."""
    purged, re_registered = uuid.uuid4(), uuid.uuid4()
    key = await _seed_rule(db_session, trigger_source="workflow_step.failed")
    await _purge_service(db_session).purge_user(purged)

    await _rules(db_session).handle_event(_workflow_failed(re_registered))

    assert await _deliveries(db_session, re_registered, key) == 1
    assert subject_hash(purged) != subject_hash(re_registered)
    stored = await db_session.scalar(select(PurgedSubject.subject_hash).where(PurgedSubject.subject_hash == subject_hash(purged)))
    assert stored == subject_hash(purged) and str(purged) not in stored  # only a one-way hash is kept


# ----------------------------------------------------------------------------------------------- the dispatcher
class _NoEmail:
    async def send(self, **kwargs):  # pragma: no cover - must never be reached in these tests
        raise AssertionError("no email may be sent")


class _NoAuth:
    async def get_contact_info(self, user_id):  # pragma: no cover
        raise AssertionError("no contact lookup may happen")


async def test_a_delivery_loaded_before_the_purge_writes_no_in_app_row_after_it(db_session):
    """The race the dispatcher guard closes: a delivery the dispatcher already holds when the marker lands must not
    send, nor create an in-app notification, nor count an attempt."""
    user_id = uuid.uuid4()
    key = await _seed_rule(db_session, trigger_source="workflow_step.failed")
    await _rules(db_session).handle_event(_workflow_failed(user_id))
    delivery = await db_session.scalar(select(NotificationDelivery).where(
        NotificationDelivery.recipient_user_id == user_id, NotificationDelivery.notification_key == key))
    assert delivery is not None

    await PurgedSubjectRepository(db_session).tombstone(user_id)  # the marker lands while the delivery is in hand
    service = DeliveryDispatchService(
        settings=_settings(), delivery_repo=NotificationDeliveryRepository(db_session),
        version_repo=NotificationTemplateVersionRepository(db_session), auth_client=_NoAuth(), email_provider=_NoEmail(),
        in_app_provider=DatabaseInAppProvider(in_app_repo=InAppNotificationRepository(db_session)),
        device_token_repo=DeviceTokenRepository(db_session), push_providers={})
    await service._dispatch_one(delivery)

    in_app = await db_session.scalar(select(func.count()).select_from(InAppNotification).where(
        InAppNotification.user_id == user_id))
    assert in_app == 0 and delivery.status == DeliveryStatus.PENDING and delivery.attempts == 0


# ----------------------------------------------------------------------------------------------- concurrency
@pytest_asyncio.fixture
async def committed():
    """Real, separately committed sessions (the purge and the consumer run on different connections)."""
    created: dict[str, list] = {"keys": [], "users": []}
    yield created
    async with database.session_scope() as session:
        for user_id in created["users"]:
            await session.execute(delete(NotificationDelivery).where(NotificationDelivery.recipient_user_id == user_id))
            await session.execute(delete(PurgedSubject).where(PurgedSubject.subject_hash == subject_hash(user_id)))
        for key in created["keys"]:
            await session.execute(delete(NotificationRule).where(NotificationRule.notification_key == key))
            template_ids = select(NotificationTemplate.id).where(NotificationTemplate.notification_key == key)
            await session.execute(delete(NotificationTemplateVersion).where(NotificationTemplateVersion.template_id.in_(template_ids)))
            await session.execute(delete(NotificationTemplate).where(NotificationTemplate.notification_key == key))
    await database.dispose()


async def test_an_event_racing_the_purge_never_survives_it(committed):
    """Either the consumer's write commits before the purge takes the subject's lock (and the purge deletes it), or
    it waits for the purge and then sees the marker — whichever wins, nothing is left."""
    async with database.session_scope() as session:
        committed["keys"].append(await _seed_rule(session, trigger_source="workflow_step.failed"))

    async def consume(user_id):
        async with database.session_scope() as session:
            await _rules(session).handle_event(_workflow_failed(user_id))

    async def purge(user_id):
        async with database.session_scope() as session:
            await _purge_service(session).purge_user(user_id)

    for _ in range(5):
        user_id = uuid.uuid4()
        committed["users"].append(user_id)
        await consume(user_id)
        await asyncio.gather(purge(user_id), *(consume(user_id) for _ in range(3)))
        async with database.session_scope() as session:
            assert await _deliveries(session, user_id) == 0
