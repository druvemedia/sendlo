"""Phase 1B: review-service owner notifications.

review-service publishes, through its outbox, two outcomes a business owner acts on:

* `review.private_feedback_submitted` -> `review_private_feedback_received`
* `review.review_collected`           -> `review_collected`

From event version 2 both carry the business owner as `user_id` (`review.businesses.user_id`, resolved by
review-service from campaign -> location -> business). This module checks the consumer side:

* only these two review events are bound; the other review.* events are not;
* the activation payloads in `docs/notifications/activation/` (what an administrator submits; no migration
  seeds these keys) ship the rules disabled, use only the business id and the rating, and link to the
  business's own Review Collector inbox;
* once enabled, the owner on the event, and nobody else, gets one in-app and one email delivery; another
  business's event goes to its own owner with its own link;
* a missing, malformed or version-1 (owner-less) event notifies nobody and does not fail;
* redelivery, an outbox retry and a burst in one hour are one notification per business;
* no feedback text, customer words or customer details reach a delivery or a rendered notification;
* a disabled rule delivers nothing.

Templates and rules are created inside each test's rolled-back transaction, except in the API test, which goes
through the real endpoints and deletes what it created. The broker test uses a throwaway exchange and queue on a
loopback RabbitMQ only.
"""

import asyncio
import contextlib
import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import aio_pika
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from app.core.config import Settings, get_settings
from app.core.notification_links import ROUTE_MAP, safe_action_url, safe_email_url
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
from app.services.rules_engine_service import _VARIABLE_EXTRACTORS, RulesEngineService
from app.workers.notification_event_consumer import ROUTING_KEYS
from sendlo_shared.event_bus import (
    EVENT_REGISTRY,
    EventConsumer,
    EventPublisher,
    ReviewCollectedEvent,
    ReviewPageViewedEvent,
    ReviewPrivateFeedbackSubmittedEvent,
)
from sendlo_shared.rabbitmq import RabbitMQClient

SETTINGS = Settings(FRONTEND_BASE_URL="https://app.example.com")
PUSH_ON = Settings(FRONTEND_BASE_URL="https://app.example.com", NOTIFICATIONS_PUSH_ENABLED=True)

PF_SOURCE, PF_KEY = "review.private_feedback_submitted", "review_private_feedback_received"
RC_SOURCE, RC_KEY = "review.review_collected", "review_collected"
KEYS = (PF_KEY, RC_KEY)
SOURCE_OF = {PF_KEY: PF_SOURCE, RC_KEY: RC_SOURCE}
TAB_OF = {PF_KEY: "feedback", RC_KEY: "reviews"}

_ACTIVATION = Path(__file__).resolve().parents[2] / "docs" / "notifications" / "activation"
SPECS = {key: json.loads((_ACTIVATION / f"{key}.json").read_text(encoding="utf-8")) for key in KEYS}

T0 = datetime(2026, 12, 23, 10, 15, tzinfo=timezone.utc)

# What a customer may type. None of it is on the events; these prove none of it is added on the way.
CUSTOMER_TEXT = ("Staff were rude", "9876543210", "asha@example.com", "Asha Verma")


def _pf(owner, business=None, *, rating=2, occurred_at=T0, **overrides) -> ReviewPrivateFeedbackSubmittedEvent:
    fields = dict(
        user_id=None if owner is None else str(owner), business_id=str(business or uuid.uuid4()),
        location_id=str(uuid.uuid4()), campaign_id=str(uuid.uuid4()), session_id=str(uuid.uuid4()),
        rating=rating, private_feedback_id=str(uuid.uuid4()), text_length=42, occurred_at=occurred_at,
    )
    fields.update(overrides)
    return ReviewPrivateFeedbackSubmittedEvent(**fields)


def _rc(owner, business=None, *, rating=5, occurred_at=T0, **overrides) -> ReviewCollectedEvent:
    fields = dict(
        user_id=None if owner is None else str(owner), business_id=str(business or uuid.uuid4()),
        location_id=str(uuid.uuid4()), campaign_id=str(uuid.uuid4()), session_id=str(uuid.uuid4()),
        rating=rating, review_collection_id=str(uuid.uuid4()), service_ids=[str(uuid.uuid4())],
        question_set_version_ids=[str(uuid.uuid4())], question_count=4, answered_count=4, words_length=88,
        occurred_at=occurred_at,
    )
    fields.update(overrides)
    return ReviewCollectedEvent(**fields)


BUILD = {PF_KEY: _pf, RC_KEY: _rc}
both_keys = pytest.mark.parametrize("key", KEYS)


def _inbox(key: str, business) -> str:
    return f"/reviews?business={business}&section=inbox&inboxTab={TAB_OF[key]}"


# ============================================================================================== pure checks
def test_exactly_these_two_review_events_are_bound():
    assert [k for k in ROUTING_KEYS if k.startswith("review.")] == [PF_SOURCE, RC_SOURCE]
    other_review_events = {name for name in EVENT_REGISTRY if name.startswith("review.")} - {PF_SOURCE, RC_SOURCE}
    assert len(other_review_events) == 13
    assert not other_review_events & set(ROUTING_KEYS)
    assert not set(ROUTING_KEYS) & en.NEVER_BOUND_HIGH_VOLUME_EVENTS


@both_keys
def test_the_event_round_trips_as_review_service_publishes_it(key):
    event = BUILD[key](uuid.uuid4())
    wire = json.loads(json.dumps(event.model_dump(mode="json")))  # what the outbox publisher puts on the queue
    assert wire["event_version"] == 2
    assert EVENT_REGISTRY[wire["event_name"]].model_validate(wire) == event


@both_keys
def test_variables_are_the_business_id_and_rating_only(key):
    business = uuid.uuid4()
    variables = _VARIABLE_EXTRACTORS[SOURCE_OF[key]](BUILD[key](uuid.uuid4(), business, rating=3), SETTINGS)
    assert variables == {"business_id": str(business), "rating": "3"}
    assert set(variables) == NOTIFICATION_VARIABLE_ALLOWLIST[key]


@both_keys
def test_text_or_contact_details_smuggled_into_a_payload_never_become_variables(key):
    """A payload with extra fields (a future or tampered producer) is parsed into the contract, which drops
    them; the extractor reads named fields only."""
    wire = BUILD[key](uuid.uuid4()).model_dump(mode="json")
    wire.update(feedback_text=CUSTOMER_TEXT[0], customer_words=CUSTOMER_TEXT[0], customer_phone=CUSTOMER_TEXT[1],
                customer_email=CUSTOMER_TEXT[2], customer_name=CUSTOMER_TEXT[3])
    event = EVENT_REGISTRY[wire["event_name"]].model_validate(wire)
    variables = _VARIABLE_EXTRACTORS[SOURCE_OF[key]](event, SETTINGS)
    assert not any(text in json.dumps(variables) for text in CUSTOMER_TEXT)


@both_keys
@pytest.mark.parametrize("business_id,rating,notifies", [
    ("VALID", 1, True), ("VALID", 3, True), ("VALID", 5, True),
    ("VALID", 0, False), ("VALID", 6, False), ("VALID", -1, False),
    ("not-a-uuid", 2, False), ("", 2, False), ("../../admin", 2, False),
    ("00000000-0000-0000-0000-000000000000&inboxTab=x", 2, False),
])
def test_gate_needs_a_real_business_id_and_a_star_rating(key, business_id, rating, notifies):
    business = str(uuid.uuid4()) if business_id == "VALID" else business_id
    event = BUILD[key](uuid.uuid4(), business_id=business, rating=rating)
    assert en.EVENT_GATES[SOURCE_OF[key]](event, T0) is notifies


@both_keys
def test_collapse_key_is_per_business_per_hour_not_per_event(key):
    collapse, build = en.COLLAPSE_KEYS[key], BUILD[key]
    owner, business = uuid.uuid4(), uuid.uuid4()
    first = build(owner, business)
    same_hour = build(owner, business, occurred_at=T0 + timedelta(minutes=44))
    assert first.event_id != same_hour.event_id
    assert collapse(first) == collapse(same_hour)
    assert collapse(first) != collapse(build(owner, business, occurred_at=T0 + timedelta(hours=1)))
    assert collapse(first) != collapse(build(owner))  # another business
    ist = T0.astimezone(timezone(timedelta(hours=5, minutes=30)))
    assert collapse(first) == collapse(build(owner, business, occurred_at=ist))  # same instant, other offset
    assert len(collapse(first)) <= 150


def test_the_two_keys_never_collapse_into_each_other():
    owner, business = uuid.uuid4(), uuid.uuid4()
    assert en.COLLAPSE_KEYS[PF_KEY](_pf(owner, business)) != en.COLLAPSE_KEYS[RC_KEY](_rc(owner, business))


@both_keys
def test_activation_spec_ships_disabled_optional_and_without_push(key):
    spec = SPECS[key]
    rule = spec["rule"]
    assert spec["notification_key"] == rule["notification_key"] == key
    assert rule["trigger_type"] == "EVENT" and rule["trigger_source"] == SOURCE_OF[key]
    assert rule["enabled"] is False  # the API's own default is enabled: the payload must say otherwise
    assert rule["condition"] is None
    # The mobile app has no review inbox to open, so no push.
    assert {t["channel"] for t in spec["templates"]} == set(rule["channels"]) == {"IN_APP", "EMAIL"}
    assert {t["preference_tier"] for t in spec["templates"]} == {"OPTIONAL"}
    assert spec["category"] == TemplateCategory.PRODUCT.value


@both_keys
def test_activation_templates_render_with_real_variables_and_link_to_the_owners_inbox(key):
    business = uuid.uuid4()
    variables = _VARIABLE_EXTRACTORS[SOURCE_OF[key]](BUILD[key](uuid.uuid4(), business, rating=2), SETTINGS)
    content = {t["channel"]: t["content"] for t in SPECS[key]["templates"]}

    title, body, _icon, action_url = render_in_app(content=content["IN_APP"], variables=variables)
    assert "2 out of 5" in body and "{{" not in title + body
    assert action_url == _inbox(key, business)
    assert safe_action_url(action_url, app_origin=SETTINGS.frontend_base_url) == action_url
    assert urlsplit(action_url).path == ROUTE_MAP["reviews"].in_app_path

    subject, html_body, text_body = render_email(content=content["EMAIL"], variables=variables)
    assert "{{" not in subject + html_body + text_body
    [button] = [b for b in content["EMAIL"]["blocks"] if b["type"] == "button"]
    rendered_url = button["url"].replace("{{business_id}}", str(business))
    assert safe_email_url(rendered_url, app_origin=SETTINGS.frontend_base_url) == (
        SETTINGS.frontend_base_url + _inbox(key, business)
    )
    # Sendlo never posts to Google; the wording must not say it did.
    assert "google" not in (title + body + subject + text_body).lower()


@both_keys
def test_templates_use_no_variable_beyond_the_allowlist(key):
    for template in SPECS[key]["templates"]:
        text = json.dumps(template["content"])
        used = set(re.findall(r"\{\{(\w+)\}\}", text))
        assert used <= NOTIFICATION_VARIABLE_ALLOWLIST[key]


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


async def _activate(session, key: str, *, enabled: bool) -> NotificationRule:
    """What an administrator does with the activation payloads, through the same services the API uses."""
    spec = SPECS[key]
    templates = NotificationTemplateService(
        template_repo=NotificationTemplateRepository(session),
        version_repo=NotificationTemplateVersionRepository(session),
        delivery_repo=NotificationDeliveryRepository(session),
        email_provider=None,
    )
    admin = uuid.uuid4()
    for t in spec["templates"]:
        template = await templates.create_template(
            notification_key=key, channel=Channel(t["channel"]), name=t["name"],
            category=TemplateCategory(spec["category"]), preference_tier=PreferenceTier(t["preference_tier"]),
        )
        version = await templates.create_version(template_id=template.id, content=t["content"], created_by=admin)
        await templates.publish_version(template_id=template.id, version_id=version.id)
    rule = spec["rule"]
    return await NotificationRuleService(rule_repo=NotificationRuleRepository(session)).create_rule(
        notification_key=key, trigger_type=TriggerType(rule["trigger_type"]), trigger_source=rule["trigger_source"],
        channels=rule["channels"], condition=rule["condition"], enabled=enabled,
    )


@pytest_asyncio.fixture
async def active(db_session):
    for key in KEYS:
        await _activate(db_session, key, enabled=True)
    yield db_session


async def _rows(session, user_id) -> list[NotificationDelivery]:
    return list((await session.execute(
        select(NotificationDelivery).where(NotificationDelivery.recipient_user_id == user_id)
    )).scalars().all())


async def _rows_for_business(session, business) -> list[NotificationDelivery]:
    rows = (await session.execute(
        select(NotificationDelivery).where(NotificationDelivery.notification_key.in_(KEYS))
    )).scalars().all()
    return [r for r in rows if (r.variables or {}).get("business_id") == str(business)]


@pytest.mark.asyncio
@both_keys
async def test_the_owner_on_the_event_gets_one_in_app_and_one_email(active, key):
    owner, someone_else, business = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _engine(active).handle_event(BUILD[key](owner, business, rating=2))

    rows = await _rows(active, owner)
    assert sorted(r.channel.value for r in rows) == ["EMAIL", "IN_APP"]
    for row in rows:
        assert row.notification_key == key
        assert row.variables == {"business_id": str(business), "rating": "2"}
        assert row.status == DeliveryStatus.PENDING
        assert row.triggering_event_id.startswith("collapse:")
    assert await _rows(active, someone_else) == []


@pytest.mark.asyncio
async def test_different_businesses_notify_their_own_owners_with_their_own_links(active):
    owner_a, owner_b = uuid.uuid4(), uuid.uuid4()
    business_a, business_b = uuid.uuid4(), uuid.uuid4()
    for build in (_pf, _rc):
        await _engine(active).handle_event(build(owner_a, business_a))
        await _engine(active).handle_event(build(owner_b, business_b))

    content = {
        key: {t["channel"]: t["content"] for t in SPECS[key]["templates"]}["IN_APP"] for key in KEYS
    }
    for owner, mine, theirs in ((owner_a, business_a, business_b), (owner_b, business_b, business_a)):
        rows = await _rows(active, owner)
        assert sorted((r.notification_key, r.channel.value) for r in rows) == sorted(
            (k, c) for k in KEYS for c in ("EMAIL", "IN_APP")
        )
        for row in rows:
            assert row.variables["business_id"] == str(mine)
            _t, _b, _i, url = render_in_app(content=content[row.notification_key], variables=row.variables)
            assert url == _inbox(row.notification_key, mine)
            assert str(theirs) not in url
    # Each business's notifications went to its owner only.
    assert {r.recipient_user_id for r in await _rows_for_business(active, business_a)} == {owner_a}
    assert {r.recipient_user_id for r in await _rows_for_business(active, business_b)} == {owner_b}


@pytest.mark.asyncio
async def test_one_owner_with_two_businesses_gets_one_notification_per_business(active):
    owner, business_a, business_b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _engine(active).handle_event(_pf(owner, business_a))
    await _engine(active).handle_event(_pf(owner, business_b))
    rows = [r for r in await _rows(active, owner) if r.channel == Channel.IN_APP]
    assert sorted(r.variables["business_id"] for r in rows) == sorted([str(business_a), str(business_b)])


@pytest.mark.asyncio
@both_keys
@pytest.mark.parametrize("owner", [None, "", "not-a-uuid", "1234", "'; drop table x; --"])
async def test_a_missing_or_invalid_owner_notifies_nobody_and_does_not_fail(active, key, owner):
    business = uuid.uuid4()
    await _engine(active).handle_event(BUILD[key](None, business, user_id=owner))
    assert await _rows_for_business(active, business) == []


@pytest.mark.asyncio
@both_keys
async def test_a_version_1_event_without_an_owner_notifies_nobody(active, key):
    """An event review-service enqueued before this change, published after it."""
    business = uuid.uuid4()
    wire = BUILD[key](uuid.uuid4(), business).model_dump(mode="json")
    del wire["user_id"]
    wire["event_version"] = 1
    event = EVENT_REGISTRY[wire["event_name"]].model_validate(wire)
    await _engine(active).handle_event(event)
    assert await _rows_for_business(active, business) == []


@pytest.mark.asyncio
@both_keys
async def test_an_invalid_business_or_rating_notifies_nobody(active, key):
    owner = uuid.uuid4()
    await _engine(active).handle_event(BUILD[key](owner, business_id="not-a-uuid"))
    await _engine(active).handle_event(BUILD[key](owner, rating=0))
    await _engine(active).handle_event(BUILD[key](owner, rating=9))
    assert await _rows(active, owner) == []


@pytest.mark.asyncio
@both_keys
async def test_redelivery_and_an_outbox_retry_are_one_notification(active, key):
    owner, business = uuid.uuid4(), uuid.uuid4()
    event = BUILD[key](owner, business)
    # The outbox publisher rebuilds each attempt from the stored payload, keeping event_id and occurred_at.
    retried = EVENT_REGISTRY[event.event_name].model_validate(json.loads(json.dumps(event.model_dump(mode="json"))))
    assert (retried.event_id, retried.occurred_at) == (event.event_id, event.occurred_at)
    for e in (event, event, retried):
        await _engine(active).handle_event(e)
    assert sorted(r.channel.value for r in await _rows(active, owner)) == ["EMAIL", "IN_APP"]


@pytest.mark.asyncio
@both_keys
async def test_a_burst_in_one_hour_is_one_notification_and_the_next_hour_notifies_again(active, key):
    owner, business = uuid.uuid4(), uuid.uuid4()
    for minutes in (0, 20, 44):
        await _engine(active).handle_event(BUILD[key](owner, business, occurred_at=T0 + timedelta(minutes=minutes)))
    assert len(await _rows(active, owner)) == 2

    await _engine(active).handle_event(BUILD[key](owner, business, occurred_at=T0 + timedelta(minutes=50)))
    await _engine(active).handle_event(BUILD[key](owner, business, occurred_at=T0 + timedelta(hours=1)))
    assert len(await _rows(active, owner)) == 4


@pytest.mark.asyncio
@both_keys
async def test_no_customer_text_reaches_a_delivery_or_a_rendered_notification(active, key):
    owner, business = uuid.uuid4(), uuid.uuid4()
    wire = BUILD[key](owner, business).model_dump(mode="json")
    wire.update(feedback_text=" ".join(CUSTOMER_TEXT), customer_words=" ".join(CUSTOMER_TEXT),
                customer_phone=CUSTOMER_TEXT[1], customer_email=CUSTOMER_TEXT[2])
    await _engine(active).handle_event(EVENT_REGISTRY[wire["event_name"]].model_validate(wire))

    content = {t["channel"]: t["content"] for t in SPECS[key]["templates"]}
    rows = await _rows(active, owner)
    assert len(rows) == 2
    for row in rows:
        assert set(row.variables) == {"business_id", "rating"}
        if row.channel == Channel.IN_APP:
            rendered = " ".join(str(v) for v in render_in_app(content=content["IN_APP"], variables=row.variables))
        else:
            rendered = " ".join(render_email(content=content["EMAIL"], variables=row.variables))
        for text in CUSTOMER_TEXT:
            assert text not in json.dumps(row.variables) and text not in rendered


@pytest.mark.asyncio
@both_keys
async def test_nothing_is_sent_until_an_administrator_enables_the_rule(db_session, key):
    rule = await _activate(db_session, key, enabled=SPECS[key]["rule"]["enabled"])
    owner = uuid.uuid4()
    await _engine(db_session).handle_event(BUILD[key](owner))
    assert await _rows(db_session, owner) == []

    rule.enabled = True
    await db_session.flush()
    await _engine(db_session).handle_event(BUILD[key](owner))
    assert len(await _rows(db_session, owner)) == 2


@pytest.mark.asyncio
@both_keys
async def test_no_rule_at_all_is_a_quiet_no_op(db_session, key):
    owner = uuid.uuid4()
    await _engine(db_session).handle_event(BUILD[key](owner))
    assert await _rows(db_session, owner) == []


@pytest.mark.asyncio
@both_keys
async def test_no_push_even_with_a_registered_device_and_push_switched_on(active, key):
    owner = uuid.uuid4()
    active.add(DeviceToken(
        user_id=owner, platform=Platform.ANDROID, device_id=f"device-{uuid.uuid4().hex[:8]}",
        credential={"registration_token": f"fcm-{uuid.uuid4().hex}"}, is_valid=True,
    ))
    await active.flush()
    await _engine(active, PUSH_ON).handle_event(BUILD[key](owner))
    assert sorted(r.channel.value for r in await _rows(active, owner)) == ["EMAIL", "IN_APP"]


@pytest.mark.asyncio
@both_keys
async def test_optional_channels_follow_the_owners_preferences(active, key):
    owner = uuid.uuid4()
    preference = await NotificationPreferenceRepository(active).get_or_create_for_user(owner)
    preference.optional_channels = {"email": False, "push": True, "in_app": True, "sms": False}
    await active.flush()

    await _engine(active).handle_event(BUILD[key](owner))
    status = {r.channel: r.status for r in await _rows(active, owner)}
    assert status == {Channel.IN_APP: DeliveryStatus.PENDING, Channel.EMAIL: DeliveryStatus.SUPPRESSED}


# ================================================================================================= API path
def _admin_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {get_settings().admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": str(uuid.uuid4()),
    }


async def _delete_activation(template_ids: list[str], rule_ids: list[str]) -> None:
    try:
        async with database.session_scope() as session:
            if rule_ids:
                await session.execute(delete(NotificationRule).where(NotificationRule.id.in_(rule_ids)))
            if template_ids:
                await session.execute(
                    delete(NotificationTemplateVersion).where(NotificationTemplateVersion.template_id.in_(template_ids))
                )
                await session.execute(delete(NotificationTemplate).where(NotificationTemplate.id.in_(template_ids)))
    finally:
        await database.dispose()  # this ran in its own event loop: never hand its connections to the next one


async def _existing_activation_rows(key: str) -> int:
    try:
        async with database.session_scope() as session:
            templates = await session.scalar(
                select(func.count()).select_from(NotificationTemplate).where(NotificationTemplate.notification_key == key)
            )
            rules = await session.scalar(
                select(func.count()).select_from(NotificationRule).where(NotificationRule.notification_key == key)
            )
            return templates + rules
    finally:
        await database.dispose()  # see `_delete_activation`


@both_keys
def test_the_documented_activation_payloads_are_accepted_by_the_internal_api(key):
    """The runbook's steps, against the real endpoints: two templates, one published version each, and the rule
    created disabled. Everything created here is deleted again."""
    spec = SPECS[key]
    assert asyncio.run(_existing_activation_rows(key)) == 0, f"test database already has {key} rows"
    template_ids: list[str] = []
    rule_ids: list[str] = []
    try:
        with TestClient(app) as client:
            headers = _admin_headers()
            for t in spec["templates"]:
                created = client.post("/api/v1/internal/templates", headers=headers, json={
                    "notification_key": key, "channel": t["channel"], "name": t["name"],
                    "category": spec["category"], "preference_tier": t["preference_tier"],
                })
                assert created.status_code == 200, created.text
                template_id = created.json()["data"]["id"]
                template_ids.append(template_id)
                version = client.post(f"/api/v1/internal/templates/{template_id}/versions", headers=headers,
                                      json={"content": t["content"]})
                assert version.status_code == 200, version.text
                assert set(version.json()["data"]["variables_used"]) == {"business_id", "rating"}
                version_id = version.json()["data"]["id"]
                published = client.post(
                    f"/api/v1/internal/templates/{template_id}/versions/{version_id}/publish", headers=headers
                )
                assert published.status_code == 200, published.text

            rule = client.post("/api/v1/internal/rules", headers=headers, json=spec["rule"])
            assert rule.status_code == 200, rule.text
            rule_ids.append(rule.json()["data"]["id"])
            assert rule.json()["data"]["enabled"] is False

            # A template asking for feedback text (or anything the event does not supply) is refused, not stored.
            for token in ("feedback_text", "customer_words", "customer_name", "customer_phone"):
                bad = client.post(f"/api/v1/internal/templates/{template_ids[0]}/versions", headers=headers,
                                  json={"content": {"title": "x", "body": "{{%s}}" % token}})
                assert bad.status_code in (400, 422), bad.text
    finally:
        asyncio.run(_delete_activation(template_ids, rule_ids))
    assert asyncio.run(_existing_activation_rows(key)) == 0


# ============================================================================================== real broker
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
QUEUE_SAFETY_EXPIRY_MS = 10 * 60 * 1000


@pytest.mark.asyncio
async def test_the_consumer_receives_both_events_from_the_broker_and_the_owner_is_notified(active):
    """The consumer's own `ROUTING_KEYS` and `EventConsumer`, against a real RabbitMQ: both events arrive typed,
    with the owner, and an unbound review event does not. A throwaway exchange and queue are used, so the shared
    `sendlo.events` exchange and the service's queue are never touched; only a loopback broker is used."""
    url = get_settings().rabbitmq_url
    if (urlsplit(url).hostname or "") not in LOOPBACK_HOSTS:
        pytest.skip("RabbitMQ is not on a loopback host: this test never uses a remote broker")
    client = RabbitMQClient(url)
    try:
        await asyncio.wait_for(client.connect(), timeout=5)
    except Exception:  # noqa: BLE001 - any failure to connect means "no broker here"
        if os.environ.get("CI") == "true":
            pytest.fail("RabbitMQ is not reachable in CI")
        pytest.skip("no local RabbitMQ")

    exchange = f"p1b_it_{uuid.uuid4().hex}"
    queue = f"{exchange}.q"
    received: list = []
    try:
        await EventConsumer(client, exchange_name=exchange).consume(
            queue_name=queue, routing_keys=ROUTING_KEYS, handler=lambda e: _collect(received, e),
            queue_arguments={"x-expires": QUEUE_SAFETY_EXPIRY_MS},
        )
        owner, business = uuid.uuid4(), uuid.uuid4()
        publisher = EventPublisher(client, exchange_name=exchange)
        unbound = ReviewPageViewedEvent(business_id=str(business), location_id=str(uuid.uuid4()),
                                        campaign_id=str(uuid.uuid4()), public_token="t")
        sent = [_pf(owner, business), unbound, _rc(owner, business)]
        for event in sent:
            await publisher.publish(event)
        for _ in range(100):
            if len(received) >= 2:
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)  # time for anything unexpected to arrive too
    finally:
        with contextlib.suppress(Exception):
            with contextlib.suppress(Exception):  # only the queue and exchange this test created
                await client.channel.queue_delete(queue)
            with contextlib.suppress(Exception):
                await client.channel.exchange_delete(exchange)
        await client.close()

    assert [e.event_name for e in received] == [PF_SOURCE, RC_SOURCE]
    assert [type(e) for e in received] == [ReviewPrivateFeedbackSubmittedEvent, ReviewCollectedEvent]
    assert [e.event_id for e in received] == [sent[0].event_id, sent[2].event_id]
    assert all(e.user_id == str(owner) and e.event_version == 2 for e in received)

    for event in received:
        await _engine(active).handle_event(event)
    assert sorted((r.notification_key, r.channel.value) for r in await _rows(active, owner)) == sorted(
        (k, c) for k in KEYS for c in ("EMAIL", "IN_APP")
    )


async def _collect(received: list, event) -> None:
    received.append(event)
