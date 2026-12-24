"""Unified Notifications Phase 1 follow-up: `subscription.past_due` -> `subscription_past_due`.

payment-service publishes `subscription.past_due` when a renewal is due and unpaid (AUTO: a failed renewal
charge; MANUAL: the period ended without payment). This module checks the consumer side against the migrated
schema:

* the activation payloads in `docs/notifications/activation/subscription_past_due.json` (what an
  administrator submits through the internal templates and rules API; no migration seeds this key) only use
  variables the event supplies, link only to safe destinations, and ship the rule disabled;
* once a rule exists and is enabled, a past-due event creates one in-app, email and push delivery for the
  subscription's owner only, with formatted variables and no provider text;
* duplicates (redelivery, or the same transition published again) collapse to one notification per
  subscription per billing period, while a later period notifies again;
* transitions from a plan the user never held, and a disabled rule, notify nobody;
* mandatory channels ignore preferences, the optional push channel follows them.

Templates and the rule are created inside each test's rolled-back transaction, except in the API test, which
goes through the real endpoints and deletes what it created.
"""

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from app.core.config import Settings, get_settings
from app.core.notification_links import safe_action_url, safe_deep_link
from app.core.variable_allowlist import NOTIFICATION_VARIABLE_ALLOWLIST
from app.db.session import database
from app.main import app
from app.models.device_token import DeviceToken
from app.models.enums import Channel, DeliveryStatus, Platform, PreferenceTier, TemplateCategory, TriggerType
from app.models.notification_delivery import NotificationDelivery
from app.models.notification_rule import NotificationRule
from app.models.notification_template import NotificationTemplate
from app.models.notification_template_version import NotificationTemplateVersion
from app.repositories.device_token_repository import DeviceTokenRepository
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_preference_repository import NotificationPreferenceRepository
from app.repositories.notification_rule_repository import NotificationRuleRepository
from app.repositories.notification_template_repository import NotificationTemplateRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository
from app.services import event_notifications as en
from app.services.email_renderer import render_email
from app.services.in_app_renderer import render_in_app
from app.services.notification_rule_service import NotificationRuleService
from app.services.notification_template_service import NotificationTemplateService
from app.services.push_renderer import render_push
from app.services.rules_engine_service import _VARIABLE_EXTRACTORS, RulesEngineService
from app.workers.notification_event_consumer import ROUTING_KEYS
from sendlo_shared.event_bus import EVENT_REGISTRY, SubscriptionPastDueEvent

SETTINGS = Settings(FRONTEND_BASE_URL="https://app.example.com")
PUSH_ON = Settings(FRONTEND_BASE_URL="https://app.example.com", NOTIFICATIONS_PUSH_ENABLED=True, DEVICE_REGISTRATION_SESSION_CHECK_ENABLED=True)
KEY = "subscription_past_due"
SOURCE = "subscription.past_due"
SPEC_PATH = Path(__file__).resolve().parents[2] / "docs" / "notifications" / "activation" / "subscription_past_due.json"
SPEC = json.loads(SPEC_PATH.read_text(encoding="utf-8"))

PERIOD_END = datetime(2026, 12, 20, 9, 30, tzinfo=timezone.utc)
GRACE_UNTIL = PERIOD_END + timedelta(days=7)


def _past_due(user_id, *, subscription_id=None, previous_status="ACTIVE", period_end=PERIOD_END,
              grace_until=GRACE_UNTIL, renewal_mode="AUTO") -> SubscriptionPastDueEvent:
    return SubscriptionPastDueEvent(
        user_id=str(user_id), subscription_id=str(subscription_id or uuid.uuid4()), plan_id=str(uuid.uuid4()),
        previous_status=previous_status, current_period_end=period_end, grace_until=grace_until,
        plan_name="Pro", billing_interval="MONTHLY", amount=199900, currency="INR", renewal_mode=renewal_mode,
    )


# ============================================================================================== pure checks
def test_the_event_is_bound_registered_and_round_trips_as_payment_service_publishes_it():
    assert SOURCE in ROUTING_KEYS
    assert SOURCE not in en.NEVER_BOUND_HIGH_VOLUME_EVENTS
    event = _past_due(uuid.uuid4())
    wire = json.loads(json.dumps(event.model_dump(mode="json")))  # what EventPublisher puts on the queue
    assert EVENT_REGISTRY[wire["event_name"]].model_validate(wire) == event


def test_variables_are_formatted_facts_only():
    variables = _VARIABLE_EXTRACTORS[SOURCE](_past_due(uuid.uuid4()), SETTINGS)
    assert variables == {"plan_name": "Pro", "amount": "\u20b91,999.00", "payment_deadline": "by 27 Dec 2026"}
    assert set(variables) == NOTIFICATION_VARIABLE_ALLOWLIST[KEY]


def test_without_a_grace_deadline_the_wording_says_now():
    variables = _VARIABLE_EXTRACTORS[SOURCE](_past_due(uuid.uuid4(), period_end=None, grace_until=None), SETTINGS)
    assert variables["payment_deadline"] == "now"


@pytest.mark.parametrize("previous_status,notifies", [
    ("ACTIVE", True), ("TRIAL", True), ("PENDING", False), ("PAST_DUE", False), ("CANCELLED", False),
    ("EXPIRED", False), ("", False),
])
def test_only_a_plan_the_user_held_can_become_past_due(previous_status, notifies):
    assert en.EVENT_GATES[SOURCE](_past_due(uuid.uuid4(), previous_status=previous_status), PERIOD_END) is notifies


def test_collapse_key_is_per_subscription_and_period_not_per_event():
    collapse = en.COLLAPSE_KEYS[KEY]
    sub = uuid.uuid4()
    first, again = _past_due(uuid.uuid4(), subscription_id=sub), _past_due(uuid.uuid4(), subscription_id=sub)
    assert first.event_id != again.event_id
    assert collapse(first) == collapse(again)
    assert collapse(first) != collapse(_past_due(uuid.uuid4(), subscription_id=sub, period_end=PERIOD_END + timedelta(days=30)))
    assert collapse(first) != collapse(_past_due(uuid.uuid4()))
    # Equal instants in other offsets are the same period.
    ist = PERIOD_END.astimezone(timezone(timedelta(hours=5, minutes=30)))
    assert collapse(first) == collapse(_past_due(uuid.uuid4(), subscription_id=sub, period_end=ist))
    no_period = _past_due(uuid.uuid4(), subscription_id=sub, period_end=None, grace_until=None)
    assert collapse(no_period) != collapse(first)
    assert len(collapse(first)) <= 150


def test_activation_spec_ships_disabled_and_matches_the_event():
    rule = SPEC["rule"]
    assert SPEC["notification_key"] == rule["notification_key"] == KEY
    assert rule["trigger_type"] == "EVENT" and rule["trigger_source"] == SOURCE
    assert rule["enabled"] is False  # the API's own default is enabled: the payload must say otherwise
    assert rule["condition"] is None
    assert {t["channel"] for t in SPEC["templates"]} == set(rule["channels"]) == {"IN_APP", "EMAIL", "PUSH"}
    tiers = {t["channel"]: t["preference_tier"] for t in SPEC["templates"]}
    assert tiers == {"IN_APP": "MANDATORY", "EMAIL": "MANDATORY", "PUSH": "OPTIONAL"}
    assert SPEC["category"] == TemplateCategory.BILLING.value


def test_activation_templates_render_with_real_variables_and_link_safely():
    variables = _VARIABLE_EXTRACTORS[SOURCE](_past_due(uuid.uuid4()), SETTINGS)
    content = {t["channel"]: t["content"] for t in SPEC["templates"]}

    title, body, _icon, action_url = render_in_app(content=content["IN_APP"], variables=variables)
    assert title == "Payment due"
    assert body == ("We haven't received the \u20b91,999.00 payment for your Pro plan. "
                    "Pay by 27 Dec 2026 in Billing to keep your paid features.")
    assert safe_action_url(content["IN_APP"]["action_url"], app_origin=SETTINGS.frontend_base_url) == "/billing"

    subject, html_body, text_body = render_email(content=content["EMAIL"], variables=variables)
    assert subject == "Your Sendlo payment is due"
    assert "\u20b91,999.00" in text_body and "by 27 Dec 2026" in text_body and "{{" not in text_body + html_body
    assert all(b["url"] == "/billing" for b in content["EMAIL"]["blocks"] if b["type"] == "button")

    title, body, deep_link, _image = render_push(content=content["PUSH"], variables=variables)
    assert (title, body) == ("Payment due", "Pay by 27 Dec 2026 to keep your Pro plan's paid features.")
    assert safe_deep_link(deep_link) == deep_link == "sendlo://billing"


# ============================================================================================ database checks
def _engine(session, settings: Settings = SETTINGS) -> RulesEngineService:
    return RulesEngineService(
        settings=settings,
        rule_repo=NotificationRuleRepository(session),
        template_repo=NotificationTemplateRepository(session),
        template_version_repo=NotificationTemplateVersionRepository(session),
        delivery_repo=NotificationDeliveryRepository(session),
        preference_repo=NotificationPreferenceRepository(session),
        device_token_repo=DeviceTokenRepository(session),
    )


async def _activate(session, *, enabled: bool) -> NotificationRule:
    """What an administrator does with the activation payloads, through the same services the API uses."""
    templates = NotificationTemplateService(
        template_repo=NotificationTemplateRepository(session),
        version_repo=NotificationTemplateVersionRepository(session),
        delivery_repo=NotificationDeliveryRepository(session),
        email_provider=None,
    )
    admin = uuid.uuid4()
    for spec in SPEC["templates"]:
        template = await templates.create_template(
            notification_key=KEY, channel=Channel(spec["channel"]), name=spec["name"],
            category=TemplateCategory(SPEC["category"]), preference_tier=PreferenceTier(spec["preference_tier"]),
        )
        version = await templates.create_version(template_id=template.id, content=spec["content"], created_by=admin)
        await templates.publish_version(template_id=template.id, version_id=version.id)
    rule = SPEC["rule"]
    return await NotificationRuleService(rule_repo=NotificationRuleRepository(session)).create_rule(
        notification_key=KEY, trigger_type=TriggerType(rule["trigger_type"]), trigger_source=rule["trigger_source"],
        channels=rule["channels"], condition=rule["condition"], enabled=enabled,
    )


@pytest_asyncio.fixture
async def active(db_session):
    await _activate(db_session, enabled=True)
    yield db_session


async def _rows(session, user_id) -> list[NotificationDelivery]:
    return list((await session.execute(
        select(NotificationDelivery).where(NotificationDelivery.recipient_user_id == user_id)
    )).scalars().all())


async def _register_push_device(session, user_id) -> None:
    session.add(DeviceToken(
        user_id=user_id, platform=Platform.ANDROID, device_id=f"device-{uuid.uuid4().hex[:8]}",
        credential={"registration_token": f"fcm-{uuid.uuid4().hex}"}, is_valid=True,
    ))
    await session.flush()


@pytest.mark.asyncio
async def test_a_past_due_event_notifies_its_owner_on_every_channel(active):
    owner, other = uuid.uuid4(), uuid.uuid4()
    await _register_push_device(active, owner)

    await _engine(active).handle_event(_past_due(owner))

    rows = await _rows(active, owner)
    assert sorted(r.channel.value for r in rows) == ["EMAIL", "IN_APP", "PUSH"]
    for row in rows:
        assert row.notification_key == KEY
        assert row.variables == {"plan_name": "Pro", "amount": "\u20b91,999.00", "payment_deadline": "by 27 Dec 2026"}
        assert row.triggering_event_id.startswith("collapse:subscription_past_due:")
    assert {r.status for r in rows if r.channel != Channel.PUSH} == {DeliveryStatus.PENDING}
    push = next(r for r in rows if r.channel == Channel.PUSH)
    assert push.status == DeliveryStatus.SUPPRESSED  # NOTIFICATIONS_PUSH_ENABLED is off by default (E1)
    assert await _rows(active, other) == []


@pytest.mark.asyncio
async def test_duplicates_in_one_period_are_one_notification_and_a_later_period_notifies_again(active):
    owner, sub = uuid.uuid4(), uuid.uuid4()
    for _ in range(3):  # redelivery or a re-published transition: new event ids, same period
        await _engine(active).handle_event(_past_due(owner, subscription_id=sub))
    assert sorted(r.channel.value for r in await _rows(active, owner)) == ["EMAIL", "IN_APP"]  # no push device

    await _engine(active).handle_event(_past_due(owner, subscription_id=sub, period_end=PERIOD_END + timedelta(days=31),
                                                 grace_until=GRACE_UNTIL + timedelta(days=31)))
    rows = await _rows(active, owner)
    assert len(rows) == 4
    assert {r.variables["payment_deadline"] for r in rows} == {"by 27 Dec 2026", "by 27 Jan 2027"}


@pytest.mark.asyncio
async def test_a_plan_the_user_never_held_notifies_nobody(active):
    owner = uuid.uuid4()
    for status in ("PENDING", "PAST_DUE", "CANCELLED"):
        await _engine(active).handle_event(_past_due(owner, previous_status=status))
    assert await _rows(active, owner) == []


@pytest.mark.asyncio
async def test_nothing_is_sent_until_an_administrator_enables_the_rule(db_session):
    rule = await _activate(db_session, enabled=SPEC["rule"]["enabled"])
    owner = uuid.uuid4()
    await _engine(db_session).handle_event(_past_due(owner))
    assert await _rows(db_session, owner) == []

    rule.enabled = True
    await db_session.flush()
    await _engine(db_session).handle_event(_past_due(owner))
    assert len(await _rows(db_session, owner)) == 2


@pytest.mark.asyncio
async def test_no_rule_at_all_is_a_quiet_no_op(db_session):
    owner = uuid.uuid4()
    await _engine(db_session).handle_event(_past_due(owner))
    assert await _rows(db_session, owner) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("push_allowed", [True, False])
async def test_mandatory_channels_ignore_preferences_and_push_follows_them(active, push_allowed):
    """With the push switch on (so a PUSH row's status reflects preferences, not the kill switch)."""
    owner = uuid.uuid4()
    await _register_push_device(active, owner)
    preference = await NotificationPreferenceRepository(active).get_or_create_for_user(owner)
    preference.optional_channels = {"email": False, "push": push_allowed, "in_app": False, "sms": False}
    await active.flush()

    await _engine(active, PUSH_ON).handle_event(_past_due(owner, renewal_mode="MANUAL"))

    status = {r.channel: r.status for r in await _rows(active, owner)}
    assert status[Channel.IN_APP] == DeliveryStatus.PENDING
    assert status[Channel.EMAIL] == DeliveryStatus.PENDING
    assert status[Channel.PUSH] == (DeliveryStatus.PENDING if push_allowed else DeliveryStatus.SUPPRESSED)


# ================================================================================================= API path
def _admin_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {get_settings().admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": str(uuid.uuid4()),
    }


async def _delete_activation(template_ids: list[str], rule_ids: list[str]) -> None:
    try:
        await _delete_activation_rows(template_ids, rule_ids)
    finally:
        await database.dispose()  # this ran in its own event loop: never hand its connections to the next one


async def _delete_activation_rows(template_ids: list[str], rule_ids: list[str]) -> None:
    async with database.session_scope() as session:
        if rule_ids:
            await session.execute(delete(NotificationRule).where(NotificationRule.id.in_(rule_ids)))
        if template_ids:
            await session.execute(
                delete(NotificationTemplateVersion).where(NotificationTemplateVersion.template_id.in_(template_ids))
            )
            await session.execute(delete(NotificationTemplate).where(NotificationTemplate.id.in_(template_ids)))


async def _existing_activation_rows() -> int:
    try:
        return await _count_activation_rows()
    finally:
        await database.dispose()  # see `_delete_activation`


async def _count_activation_rows() -> int:
    async with database.session_scope() as session:
        templates = await session.scalar(
            select(func.count()).select_from(NotificationTemplate).where(NotificationTemplate.notification_key == KEY)
        )
        rules = await session.scalar(
            select(func.count()).select_from(NotificationRule).where(NotificationRule.notification_key == KEY)
        )
        return templates + rules


def test_the_documented_activation_payloads_are_accepted_by_the_internal_api():
    """The runbook's steps, against the real endpoints: three templates, one published version each, and the
    rule created disabled. Everything created here is deleted again."""
    import asyncio

    assert asyncio.run(_existing_activation_rows()) == 0, "test database already has subscription_past_due rows"
    template_ids: list[str] = []
    rule_ids: list[str] = []
    try:
        with TestClient(app) as client:
            headers = _admin_headers()
            for spec in SPEC["templates"]:
                created = client.post("/api/v1/internal/templates", headers=headers, json={
                    "notification_key": KEY, "channel": spec["channel"], "name": spec["name"],
                    "category": SPEC["category"], "preference_tier": spec["preference_tier"],
                })
                assert created.status_code == 200, created.text
                template_id = created.json()["data"]["id"]
                template_ids.append(template_id)
                version = client.post(f"/api/v1/internal/templates/{template_id}/versions", headers=headers,
                                      json={"content": spec["content"]})
                assert version.status_code == 200, version.text
                assert set(version.json()["data"]["variables_used"]) <= NOTIFICATION_VARIABLE_ALLOWLIST[KEY]
                version_id = version.json()["data"]["id"]
                published = client.post(
                    f"/api/v1/internal/templates/{template_id}/versions/{version_id}/publish", headers=headers
                )
                assert published.status_code == 200, published.text

            rule = client.post("/api/v1/internal/rules", headers=headers, json=SPEC["rule"])
            assert rule.status_code == 200, rule.text
            rule_ids.append(rule.json()["data"]["id"])
            assert rule.json()["data"]["enabled"] is False

            # A template using a variable the event does not supply is refused, not stored.
            bad = client.post(f"/api/v1/internal/templates/{template_ids[0]}/versions", headers=headers,
                              json={"content": {"title": "x", "body": "{{error_description}}"}})
            assert bad.status_code in (400, 422), bad.text
    finally:
        asyncio.run(_delete_activation(template_ids, rule_ids))
    assert asyncio.run(_existing_activation_rows()) == 0
