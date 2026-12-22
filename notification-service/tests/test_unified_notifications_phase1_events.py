"""Unified Notifications Phase 1 — event integrations, against the migrated schema and the rules and
templates migration `d3e8b1f5a7c4` seeds (so these also check the seed data itself).

Covers: genuinely new Google reviews only (first-sync backfill, updates, old reviews and pre-Phase-1
events suppressed; the same review rediscovered stays one notification), burst control, one
notification per unresolved Instagram condition, replays ignored, security / payment / subscription
gates, preference tiers, owner resolution, and the account-deletion purge of condition state.

The migration seeds every Phase 1 rule DISABLED (an administrator enables each one); this module's
`db_session` enables them inside each test's own rolled-back transaction, as an administrator would.
The seed's own state is checked in `test_unified_notifications_phase1_rule_seed.py`.
"""

import importlib.util
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import func, select, update

from app.core.config import Settings
from app.core.notification_links import safe_action_url, safe_deep_link
from app.core.variable_allowlist import NOTIFICATION_VARIABLE_ALLOWLIST
from app.models.enums import Channel, DeliveryStatus
from app.models.notification_condition_state import NotificationConditionState
from app.models.notification_delivery import NotificationDelivery
from app.models.notification_rule import NotificationRule
from app.repositories.device_token_repository import DeviceTokenRepository
from app.repositories.notification_condition_state_repository import NotificationConditionStateRepository
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_preference_repository import NotificationPreferenceRepository
from app.repositories.notification_rule_repository import NotificationRuleRepository
from app.repositories.notification_template_repository import NotificationTemplateRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository
from app.repositories.purged_subject_repository import PurgedSubjectRepository
from app.services import event_notifications as en
from app.services.rules_engine_service import _VARIABLE_EXTRACTORS, RulesEngineService
from app.workers.notification_event_consumer import ROUTING_KEYS
from sendlo_shared.event_bus import (
    AuthSecurityEvent,
    GmbPostFailedEvent,
    GmbPostPublishedEvent,
    GmbReplyPublishedEvent,
    GmbReviewDiscoveredEvent,
    GmbStatusChangedEvent,
    InstagramAccountConnectedEvent,
    InstagramStatusChangedEvent,
    PaymentFailedEvent,
    PaymentRefundedEvent,
    PaymentSucceededEvent,
    SubscriptionActivatedEvent,
    SubscriptionCancelledEvent,
    SubscriptionExpiredEvent,
    SubscriptionRenewedEvent,
    TrialStartedEvent,
    WorkflowStepFailedEvent,
)

pytestmark = pytest.mark.asyncio

NOW = datetime.now(timezone.utc)
SETTINGS = Settings(FRONTEND_BASE_URL="https://app.example.com")

_MIGRATION = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "d3e8b1f5a7c4_unified_notifications_phase1_events.py"
_spec = importlib.util.spec_from_file_location("phase1_migration", _MIGRATION)
phase1_migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(phase1_migration)

PHASE1_RULE_IDS = [uuid.UUID(phase1_migration.rule_id(key)) for key, *_ in phase1_migration.SPECS]


@pytest_asyncio.fixture
async def db_session(db_session):
    """The conftest session, with the 17 seeded Phase 1 rules enabled in this test's transaction only
    (rolled back with it; the seeded rows stay disabled)."""
    result = await db_session.execute(
        update(NotificationRule).where(NotificationRule.id.in_(PHASE1_RULE_IDS)).values(enabled=True)
    )
    assert result.rowcount == len(PHASE1_RULE_IDS) == 17
    yield db_session


def _service(session) -> RulesEngineService:
    return RulesEngineService(
        settings=SETTINGS,
        rule_repo=NotificationRuleRepository(session),
        template_repo=NotificationTemplateRepository(session),
        template_version_repo=NotificationTemplateVersionRepository(session),
        delivery_repo=NotificationDeliveryRepository(session),
        preference_repo=NotificationPreferenceRepository(session),
        device_token_repo=DeviceTokenRepository(session),
    )


async def _count(session, user_id: uuid.UUID, key: str, channel: Channel | None = None, status=None) -> int:
    stmt = select(func.count()).select_from(NotificationDelivery).where(
        NotificationDelivery.recipient_user_id == user_id, NotificationDelivery.notification_key == key
    )
    if channel is not None:
        stmt = stmt.where(NotificationDelivery.channel == channel)
    if status is not None:
        stmt = stmt.where(NotificationDelivery.status == status)
    return await session.scalar(stmt)


async def _only(session, user_id: uuid.UUID, key: str, channel: Channel) -> NotificationDelivery:
    rows = (await session.execute(select(NotificationDelivery).where(
        NotificationDelivery.recipient_user_id == user_id, NotificationDelivery.notification_key == key,
        NotificationDelivery.channel == channel,
    ))).scalars().all()
    assert len(rows) == 1, rows
    return rows[0]


async def _total(session, user_id: uuid.UUID) -> int:
    return await session.scalar(
        select(func.count()).select_from(NotificationDelivery).where(NotificationDelivery.recipient_user_id == user_id)
    )


# ------------------------------------------------------------------------------------------- event factories
def _review(user_id, *, location_id=None, is_new=True, initial_sync=False, created=None, google_review_id=None,
            review_id=None):
    return GmbReviewDiscoveredEvent(
        user_id=str(user_id), gmb_account_id=str(uuid.uuid4()), gmb_location_id=str(location_id or uuid.uuid4()),
        gmb_review_id=str(review_id or uuid.uuid4()), google_review_id=google_review_id or uuid.uuid4().hex,
        google_review_resource="accounts/1/locations/2/reviews/x", is_new=is_new, initial_sync=initial_sync,
        google_create_time=created if created is not None else NOW - timedelta(minutes=5),
    )


def _ig_status(user_id, account_id, reason, *, connected=False, token_expired=True, at=None, username="shop"):
    return InstagramStatusChangedEvent(
        user_id=str(user_id), connected=connected, token_expired=token_expired, instagram_account_id=str(account_id),
        username=username, reason=reason, occurred_at=at or NOW,
    )


def _security(user_id, action, *, at=None):
    return AuthSecurityEvent(user_id=str(user_id), action=action, ip_address="203.0.113.7", occurred_at=at or NOW)


def _expired(user_id, previous_status):
    return SubscriptionExpiredEvent(
        user_id=str(user_id), subscription_id=str(uuid.uuid4()), plan_id=str(uuid.uuid4()), expired_at=NOW,
        previous_status=previous_status, plan_name="Pro", billing_interval="MONTHLY", amount=199900,
        currency="INR", renewal_mode="AUTO",
    )


def _reply(user_id, origin, *, location_id=None):
    return GmbReplyPublishedEvent(
        user_id=str(user_id), gmb_account_id=str(uuid.uuid4()), gmb_location_id=str(location_id or uuid.uuid4()),
        gmb_review_id=str(uuid.uuid4()), reply_attempt_id=str(uuid.uuid4()), origin=origin,
    )


def _post_failed(user_id, *, reason="PUBLISH_FAILED", trigger="SCHEDULED", location_id=None):
    return GmbPostFailedEvent(
        user_id=str(user_id), gmb_location_id=str(location_id or uuid.uuid4()), post_id=str(uuid.uuid4()),
        schedule_id=str(uuid.uuid4()), outcome="FAILED", reason=reason, trigger=trigger,
    )


def _workflow_failed(user_id, automation_id):
    return WorkflowStepFailedEvent(
        workflow_execution_id=str(uuid.uuid4()), automation_id=str(automation_id), user_id=str(user_id),
        workflow_id=str(uuid.uuid4()), workflow_version=1, step_order=1, step_type="SEND_DM",
        error_message="boom", attempts=1, will_retry=False,
    )


# One valid sample event per Phase 1 trigger, for the seed-integrity checks.
def _samples(user_id) -> dict:
    sub = dict(user_id=str(user_id), subscription_id=str(uuid.uuid4()), plan_id=str(uuid.uuid4()))
    billing = dict(plan_name="Pro", billing_interval="MONTHLY", currency="INR", renewal_mode="AUTO")
    return {
        "gmb.review.discovered": _review(user_id),
        "gmb.reply.published": _reply(user_id, "AUTOMATION"),
        "gmb.post.published": GmbPostPublishedEvent(user_id=str(user_id), gmb_location_id=str(uuid.uuid4()),
                                                    post_id=str(uuid.uuid4()), schedule_id=str(uuid.uuid4())),
        "gmb.post.failed": _post_failed(user_id),
        "gmb.status.changed": GmbStatusChangedEvent(user_id=str(user_id), gmb_account_id=str(uuid.uuid4()),
                                                    connected=False, token_expired=True),
        "instagram_account.connected": InstagramAccountConnectedEvent(
            user_id=str(user_id), instagram_account_id=str(uuid.uuid4()), instagram_user_id="1", username="shop"),
        "instagram_status.changed": _ig_status(user_id, uuid.uuid4(), "token_refresh_failed"),
        "auth.security_event": _security(user_id, "PHONE_CHANGED"),
        "payment.succeeded": PaymentSucceededEvent(user_id=str(user_id), payment_id=str(uuid.uuid4()),
                                                   provider_payment_id="pay_1", plan_id=str(uuid.uuid4()), amount=49900),
        "payment.failed": PaymentFailedEvent(user_id=str(user_id), payment_id=str(uuid.uuid4()),
                                             plan_id=str(uuid.uuid4()), amount=49900),
        "payment.refunded": PaymentRefundedEvent(user_id=str(user_id), payment_id=str(uuid.uuid4()),
                                                 provider_payment_id="pay_1", plan_id=str(uuid.uuid4()), amount=49900),
        "subscription.activated": SubscriptionActivatedEvent(**sub, **billing, previous_status="PENDING",
                                                             amount=199900),
        "subscription.renewed": SubscriptionRenewedEvent(**sub, **billing, payment_id=str(uuid.uuid4()), amount=199900),
        "subscription.cancelled": SubscriptionCancelledEvent(**sub, **billing, cancelled_at=NOW,
                                                             previous_status="ACTIVE", amount=199900),
        "subscription.expired": _expired(user_id, "ACTIVE"),
        "trial.started": TrialStartedEvent(**sub, trial_end=NOW + timedelta(days=7)),
    }


# ======================================================================================= seed integrity
def test_every_seeded_template_uses_only_variables_its_trigger_supplies_and_links_are_safe():
    samples = _samples(uuid.uuid4())
    for key, source, _condition, _category, channels in phase1_migration.SPECS:
        supplied = set(_VARIABLE_EXTRACTORS[source](samples[source], SETTINGS))
        allowed = NOTIFICATION_VARIABLE_ALLOWLIST[key]
        assert allowed <= supplied, (key, allowed - supplied)
        for channel, _tier, content in channels:
            used = set(phase1_migration._variables_used(content))
            assert used <= allowed, (key, channel, used - allowed)
            rendered = {name: str(value) for name, value in _VARIABLE_EXTRACTORS[source](samples[source], SETTINGS).items()}
            if channel == "IN_APP":
                assert safe_action_url(content["action_url"], app_origin=SETTINGS.frontend_base_url) == content["action_url"]
            if channel == "PUSH":
                link = content["deep_link"]
                for name, value in rendered.items():
                    link = link.replace("{{" + name + "}}", value)
                assert safe_deep_link(link) == link, (key, link)
            if channel == "EMAIL":
                assert [b["url"] for b in content["blocks"] if b["type"] == "button"] == ["/gmb"] or all(
                    b["url"].startswith("/") for b in content["blocks"] if b["type"] == "button"
                )


def test_security_notices_are_mandatory_and_have_no_email_template():
    spec = next(s for s in phase1_migration.SPECS if s[0] == "account_security_alert")
    assert {(channel, tier) for channel, tier, _ in spec[4]} == {("IN_APP", "MANDATORY"), ("PUSH", "MANDATORY")}


def test_high_volume_events_are_never_bound_and_every_phase1_trigger_is():
    assert not set(ROUTING_KEYS) & en.NEVER_BOUND_HIGH_VOLUME_EVENTS
    assert {source for _k, source, *_ in phase1_migration.SPECS} <= set(ROUTING_KEYS)


# ================================================================================================ GMB reviews
async def test_a_genuinely_new_review_notifies_once_in_app_and_without_review_content(db_session):
    user = uuid.uuid4()
    event = _review(user)
    await _service(db_session).handle_event(event)

    delivery = await _only(db_session, user, "gmb_review_received", Channel.IN_APP)
    assert delivery.variables == {"gmb_review_id": event.gmb_review_id}  # ids only: no text, reviewer or rating
    assert delivery.status == DeliveryStatus.PENDING


@pytest.mark.parametrize(
    "overrides",
    [
        {"initial_sync": True},  # first-sync backfill
        {"initial_sync": None},  # published by a gmb image from before Phase 1: cause unknown
        {"is_new": False},  # an ordinary update of a known review
        {"created": NOW - timedelta(days=8)},  # an old review surfacing late (partial first sync, sync outage)
    ],
    ids=["first-sync", "pre-phase1-event", "update", "old-review"],
)
async def test_backfills_updates_and_old_reviews_never_notify(db_session, overrides):
    user = uuid.uuid4()
    await _service(db_session).handle_event(_review(user, **overrides))
    assert await _total(db_session, user) == 0


async def test_the_same_review_rediscovered_with_a_new_event_id_is_still_one_notification(db_session):
    """The sync publishes inside its transaction; a rollback means the next pass finds the review "new" again."""
    user, location, created = uuid.uuid4(), uuid.uuid4(), NOW - timedelta(minutes=30)
    for _ in range(3):
        await _service(db_session).handle_event(
            _review(user, location_id=location, created=created, google_review_id="rev-1"))
    assert await _count(db_session, user, "gmb_review_received", Channel.IN_APP) == 1


async def test_a_burst_of_reviews_in_one_hour_is_one_notification_and_a_later_hour_another(db_session):
    user, location = uuid.uuid4(), uuid.uuid4()
    hour = NOW.replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
    for minute in (1, 15, 40, 59):
        await _service(db_session).handle_event(_review(user, location_id=location, created=hour + timedelta(minutes=minute)))
    assert await _count(db_session, user, "gmb_review_received", Channel.IN_APP) == 1
    await _service(db_session).handle_event(_review(user, location_id=location, created=hour + timedelta(minutes=61)))
    assert await _count(db_session, user, "gmb_review_received", Channel.IN_APP) == 2


async def test_reviews_of_two_locations_in_the_same_hour_are_two_notifications(db_session):
    user = uuid.uuid4()
    await _service(db_session).handle_event(_review(user))
    await _service(db_session).handle_event(_review(user))
    assert await _count(db_session, user, "gmb_review_received", Channel.IN_APP) == 2


async def test_push_fans_out_per_device_and_dedupes_per_device(db_session):
    from app.models.enums import Platform

    user, location = uuid.uuid4(), uuid.uuid4()
    for n in range(2):
        await DeviceTokenRepository(db_session).upsert(
            user_id=user, platform=Platform.ANDROID, device_id=f"p1-device-{n}-{user.hex[:8]}",
            credential={"fcm_token": f"fcm-{uuid.uuid4().hex}-{'x' * 100}"},
        )
    created = NOW - timedelta(minutes=3)
    for _ in range(2):
        await _service(db_session).handle_event(_review(user, location_id=location, created=created))
    assert await _count(db_session, user, "gmb_review_received", Channel.PUSH) == 2  # one per device, not per event


# ======================================================================================== GMB replies / posts
async def test_only_automatic_replies_notify_and_a_batch_is_one_notification(db_session):
    user, location = uuid.uuid4(), uuid.uuid4()
    await _service(db_session).handle_event(_reply(user, "OWNER", location_id=location))
    assert await _total(db_session, user) == 0  # the owner just pressed publish

    for _ in range(5):
        await _service(db_session).handle_event(_reply(user, "AUTOMATION", location_id=location))
    assert await _count(db_session, user, "gmb_reply_published", Channel.IN_APP) == 1


async def test_a_scheduled_post_failure_notifies_with_fixed_wording_never_google_text(db_session):
    user = uuid.uuid4()
    await _service(db_session).handle_event(_post_failed(user, reason="PUBLISH_FAILED"))
    delivery = await _only(db_session, user, "gmb_post_failed", Channel.IN_APP)
    assert delivery.variables["failure_message"] == en.GMB_POST_FAILURE_MESSAGES["PUBLISH_FAILED"]
    assert await _count(db_session, user, "gmb_post_failed", Channel.EMAIL) == 1

    other = uuid.uuid4()
    await _service(db_session).handle_event(_post_failed(other, reason="SOMETHING_NEW"))
    assert (await _only(db_session, other, "gmb_post_failed", Channel.IN_APP)).variables["failure_message"] == (
        en.GMB_POST_FAILURE_FALLBACK
    )


async def test_publish_now_outcomes_and_burst_failures_of_one_location(db_session):
    user, location = uuid.uuid4(), uuid.uuid4()
    await _service(db_session).handle_event(_post_failed(user, trigger="MANUAL"))
    assert await _total(db_session, user) == 0

    for reason in ("OVERDUE", "OVERDUE", "ACCOUNT_DISCONNECTED"):  # e.g. a worker outage marks several MISSED
        await _service(db_session).handle_event(_post_failed(user, reason=reason, location_id=location))
    assert await _count(db_session, user, "gmb_post_failed", Channel.IN_APP) == 1


async def test_gmb_disconnect_notifies_once_a_day_per_account(db_session):
    user, account = uuid.uuid4(), uuid.uuid4()
    for _ in range(2):
        await _service(db_session).handle_event(
            GmbStatusChangedEvent(user_id=str(user), gmb_account_id=str(account), connected=False, token_expired=True))
    await _service(db_session).handle_event(
        GmbStatusChangedEvent(user_id=str(user), gmb_account_id=str(account), connected=True, token_expired=False))
    assert await _count(db_session, user, "gmb_connection_lost", Channel.IN_APP) == 1


# ================================================================================================= Instagram
async def test_instagram_connection_lost_is_announced_once_per_unresolved_condition(db_session):
    user, account = uuid.uuid4(), uuid.uuid4()
    svc = _service(db_session)
    await svc.handle_event(_ig_status(user, account, "token_refresh_failed", at=NOW - timedelta(hours=3)))
    # Republished (the refresh worker's transaction rolled back after publishing), with a new event id.
    await svc.handle_event(_ig_status(user, account, "token_refresh_failed", at=NOW - timedelta(hours=2)))
    assert await _count(db_session, user, "instagram_connection_lost", Channel.IN_APP) == 1
    assert await _count(db_session, user, "instagram_connection_lost", Channel.EMAIL) == 1

    # Reconnected, then lost again: a new condition, a new notification.
    await svc.handle_event(_ig_status(user, account, "oauth_connected", connected=True, token_expired=False,
                                      at=NOW - timedelta(hours=1)))
    await svc.handle_event(_ig_status(user, account, "token_refresh_failed", at=NOW))
    assert await _count(db_session, user, "instagram_connection_lost", Channel.IN_APP) == 2


async def test_a_late_older_event_cannot_reopen_or_close_the_condition(db_session):
    user, account = uuid.uuid4(), uuid.uuid4()
    svc = _service(db_session)
    await svc.handle_event(_ig_status(user, account, "token_refresh_failed", at=NOW))
    # An older "refreshed" arrives late: ignored, the condition stays open...
    await svc.handle_event(_ig_status(user, account, "token_refreshed", connected=True, token_expired=False,
                                      at=NOW - timedelta(hours=5)))
    state = await NotificationConditionStateRepository(db_session).get(
        user_id=user, condition_key=en.INSTAGRAM_RECONNECT_REQUIRED, subject_key=str(account))
    assert state.is_active is True
    # ...so a later repeat of the failure is still the same condition.
    await svc.handle_event(_ig_status(user, account, "token_refresh_failed", at=NOW + timedelta(minutes=1)))
    assert await _count(db_session, user, "instagram_connection_lost", Channel.IN_APP) == 1


async def test_two_accounts_of_one_user_are_separate_conditions(db_session):
    user = uuid.uuid4()
    for account in (uuid.uuid4(), uuid.uuid4()):
        await _service(db_session).handle_event(_ig_status(user, account, "token_refresh_failed"))
    assert await _count(db_session, user, "instagram_connection_lost", Channel.IN_APP) == 2


@pytest.mark.parametrize("reason", ["rebuild", None, "something_new"])
async def test_replays_and_unknown_reasons_change_nothing(db_session, reason):
    user, account = uuid.uuid4(), uuid.uuid4()
    await _service(db_session).handle_event(_ig_status(user, account, reason))
    assert await _total(db_session, user) == 0
    assert await db_session.scalar(select(func.count()).select_from(NotificationConditionState).where(
        NotificationConditionState.recipient_user_id == user)) == 0


async def test_owner_disconnect_and_connect_are_in_app_records_only(db_session):
    user, account = uuid.uuid4(), uuid.uuid4()
    await _service(db_session).handle_event(_ig_status(user, account, "user_disconnected", token_expired=False))
    assert await _count(db_session, user, "instagram_disconnected", Channel.IN_APP) == 1
    assert await _count(db_session, user, "instagram_connection_lost") == 0

    await _service(db_session).handle_event(InstagramAccountConnectedEvent(
        user_id=str(user), instagram_account_id=str(account), instagram_user_id="1", username="shop"))
    delivery = await _only(db_session, user, "instagram_connected", Channel.IN_APP)
    assert delivery.variables == {"account_label": "@shop"}
    assert await _total(db_session, user) == 2  # nothing on email or push


# ================================================================================================== security
async def test_security_alerts_are_mandatory_carry_no_ip_and_failed_sign_ins_never_notify(db_session):
    user = uuid.uuid4()
    preference = await NotificationPreferenceRepository(db_session).get_or_create_for_user(user)
    preference.optional_channels = {"email": False, "push": False, "in_app": False, "sms": False}
    await db_session.flush()

    await _service(db_session).handle_event(_security(user, "LOGIN_FAILED"))
    assert await _total(db_session, user) == 0

    await _service(db_session).handle_event(_security(user, "PHONE_CHANGED"))
    delivery = await _only(db_session, user, "account_security_alert", Channel.IN_APP)
    assert delivery.status == DeliveryStatus.PENDING  # mandatory: preferences don't suppress it
    assert delivery.variables == {
        "security_title": en.SECURITY_ALERTS["PHONE_CHANGED"][0],
        "security_message": en.SECURITY_ALERTS["PHONE_CHANGED"][1],
    }
    assert "203.0.113.7" not in str(delivery.variables)


async def test_repeated_security_actions_within_ten_minutes_are_one_notice_but_different_actions_are_not(db_session):
    user = uuid.uuid4()
    start = NOW.replace(minute=(NOW.minute // 10) * 10, second=0, microsecond=0)
    for second in (1, 30, 90):
        await _service(db_session).handle_event(_security(user, "SESSIONS_REVOKED", at=start + timedelta(seconds=second)))
    await _service(db_session).handle_event(_security(user, "PHONE_CHANGED", at=start + timedelta(seconds=2)))
    assert await _count(db_session, user, "account_security_alert", Channel.IN_APP) == 2


# ======================================================================================== payments / billing
async def test_a_subscription_charge_is_announced_by_its_subscription_event_not_as_a_payment(db_session):
    user = uuid.uuid4()
    await _service(db_session).handle_event(PaymentSucceededEvent(
        user_id=str(user), payment_id=str(uuid.uuid4()), provider_payment_id="pay_1", plan_id=str(uuid.uuid4()),
        amount=199900, subscription_id=str(uuid.uuid4())))
    assert await _total(db_session, user) == 0

    await _service(db_session).handle_event(PaymentSucceededEvent(
        user_id=str(user), payment_id=str(uuid.uuid4()), provider_payment_id="pay_2", plan_id=str(uuid.uuid4()),
        amount=199900))
    assert (await _only(db_session, user, "payment_succeeded", Channel.IN_APP)).variables == {"amount": "\u20b91,999.00"}


async def test_an_abandoned_checkout_expiring_is_not_a_lost_plan(db_session):
    user = uuid.uuid4()
    await _service(db_session).handle_event(_expired(user, "PENDING"))
    assert await _total(db_session, user) == 0

    await _service(db_session).handle_event(_expired(user, "ACTIVE"))
    assert await _count(db_session, user, "subscription_expired", Channel.IN_APP) == 1
    assert await _count(db_session, user, "subscription_expired", Channel.EMAIL) == 1


async def test_billing_tiers_mandatory_email_is_sent_optional_in_app_respects_preferences(db_session):
    user = uuid.uuid4()
    preference = await NotificationPreferenceRepository(db_session).get_or_create_for_user(user)
    preference.optional_channels = {"email": False, "push": True, "in_app": False, "sms": True}
    await db_session.flush()

    await _service(db_session).handle_event(PaymentRefundedEvent(
        user_id=str(user), payment_id=str(uuid.uuid4()), provider_payment_id="pay_1", plan_id=str(uuid.uuid4()),
        amount=50000, is_partial=True))
    assert await _count(db_session, user, "payment_refunded", Channel.EMAIL, DeliveryStatus.PENDING) == 1
    assert await _count(db_session, user, "payment_refunded", Channel.IN_APP, DeliveryStatus.SUPPRESSED) == 1
    email = await _only(db_session, user, "payment_refunded", Channel.EMAIL)
    assert email.variables == {"amount": "\u20b9500.00", "refund_kind": "A partial refund"}


async def test_retries_of_one_failed_checkout_are_one_notification(db_session):
    user, payment_id = uuid.uuid4(), str(uuid.uuid4())
    for _ in range(3):
        await _service(db_session).handle_event(PaymentFailedEvent(
            user_id=str(user), payment_id=payment_id, plan_id=str(uuid.uuid4()), amount=49900,
            error_description="Your card was declined by the bank"))
    delivery = await _only(db_session, user, "payment_failed", Channel.IN_APP)
    assert delivery.variables == {"amount": "\u20b9499.00"}  # the provider's text is never copied


# ============================================================================== automations (burst control)
async def test_repeated_failures_of_one_automation_are_one_notification_per_hour(db_session):
    user, automation = uuid.uuid4(), uuid.uuid4()
    for _ in range(4):
        await _service(db_session).handle_event(_workflow_failed(user, automation))
    await _service(db_session).handle_event(_workflow_failed(user, uuid.uuid4()))
    assert await _count(db_session, user, "workflow_failed", Channel.IN_APP) == 2


# ================================================================================ deletion / purged subjects
async def test_a_purged_user_gets_no_condition_state_and_the_purge_removes_existing_state(db_session):
    from app.repositories.device_token_repository import DeviceTokenRepository as _D
    from app.repositories.in_app_notification_repository import InAppNotificationRepository
    from app.repositories.notification_campaign_repository import NotificationCampaignRepository
    from app.services.admin_purge_service import AdminPurgeService

    user = uuid.uuid4()
    await _service(db_session).handle_event(_ig_status(user, uuid.uuid4(), "token_refresh_failed"))
    purge = AdminPurgeService(
        preference_repo=NotificationPreferenceRepository(db_session), device_token_repo=_D(db_session),
        in_app_repo=InAppNotificationRepository(db_session), delivery_repo=NotificationDeliveryRepository(db_session),
        campaign_repo=NotificationCampaignRepository(db_session),
    )
    result = await purge.purge_user(user)
    assert result["notification_condition_states_deleted"] == 1

    await _service(db_session).handle_event(_ig_status(user, uuid.uuid4(), "token_refresh_failed"))
    assert await PurgedSubjectRepository(db_session).is_purged(user)
    assert await db_session.scalar(select(func.count()).select_from(NotificationConditionState).where(
        NotificationConditionState.recipient_user_id == user)) == 0
    assert await _total(db_session, user) == 0


# ===================================================================================================== units
def test_amounts_dates_and_collapse_keys():
    assert en.format_amount(49900, "INR") == "\u20b9499.00"
    assert en.format_amount(1999, "usd") == "19.99 USD"
    assert en.format_date(datetime(2026, 12, 22, 23, 30, tzinfo=timezone.utc)) == "22 Dec 2026"
    assert en.hour_bucket(datetime(2026, 12, 22, 10, 59, tzinfo=timezone.utc)) == "2026-12-22T10"
    long_key = en.collapse_key("x" * 200)
    assert len(long_key) <= 150 and long_key == en.collapse_key("x" * 200)


def test_rule_conditions_only_test_allowlisted_fields():
    event = _reply(uuid.uuid4(), "AUTOMATION")
    assert en.matches_condition(event, {"origin": "AUTOMATION"})
    assert en.matches_condition(event, {"origin": ["OWNER", "AUTOMATION"]})
    assert not en.matches_condition(event, {"origin": "OWNER"})
    assert not en.matches_condition(event, {"user_id": event.user_id})  # not an allowlisted field: fail closed
