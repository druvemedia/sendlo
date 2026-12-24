"""Unified Notifications Phase 2 (E1) — the push delivery switch, `NOTIFICATIONS_PUSH_ENABLED`.

Off by default. While off, no PUSH row is queued (the rules engine writes it SUPPRESSED with
`PUSH_DISABLED_REASON`, for every trigger: events, scheduled checks, campaigns, and every tier), the
dispatcher suppresses any PUSH row still PENDING without touching a provider or a device token, and
email and in-app run exactly as before, and an admin retry of a FAILED push is refused with the row left
FAILED. On: push behaves as it did before the switch existed.

Real migrated schema; providers are in-process fakes, so nothing is ever sent.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy import inspect as sa_inspect

import app.api.deps as deps
import app.workers.notification_dispatch_worker as worker
from app.core.config import Settings
from app.db.session import database
from app.main import app as fastapi_app
from app.models.device_token import DeviceToken
from app.models.enums import (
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
from app.providers.base import ProviderResult
from app.providers.in_app import DatabaseInAppProvider
from app.repositories.device_token_repository import DeviceTokenRepository
from app.repositories.in_app_notification_repository import InAppNotificationRepository
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_preference_repository import NotificationPreferenceRepository
from app.repositories.notification_rule_repository import NotificationRuleRepository
from app.repositories.notification_template_repository import NotificationTemplateRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository
from app.services.delivery_dispatch_service import PUSH_DISABLED_REASON, DeliveryDispatchService
from app.services.notification_delivery_service import PUSH_RETRY_DISABLED_MESSAGE, NotificationDeliveryService
from app.services.rules_engine_service import RulesEngineService
from app.services.scheduled_checks import ScheduledCheckHit
from sendlo_shared.event_bus import WorkflowStepFailedEvent
from sendlo_shared.exceptions import ConflictException

pytestmark = pytest.mark.asyncio

_BACKOFF = [0, 60, 300, 1800, 7200]
_CONTENT = {
    Channel.EMAIL: {"subject": "S {{n}}", "blocks": [{"type": "text", "text": "{{n}}"}]},
    Channel.IN_APP: {"title": "T {{n}}", "body": "B", "action_url": "/billing"},
    Channel.PUSH: {"title": "T {{n}}", "body": "B", "deep_link": "sendlo://billing"},
}
# The four rules Phase 0 seeds enabled (gates 2/5/6), each with EMAIL, IN_APP and PUSH.
_PHASE0_ENABLED_RULES = (
    "workflow_failed",
    "subscription_expiring_soon",
    "usage_threshold_reached",
    "instagram_token_expiring_soon",
)


class _Push:
    """Fake provider for every platform: counts calls, sends nothing."""

    def __init__(self) -> None:
        self.calls = 0

    async def send(self, *, credential, title, body, data):
        self.calls += 1
        return ProviderResult(success=True, provider_message_id="fake-1")


class _Email:
    def __init__(self) -> None:
        self.calls = 0

    async def send(self, *, to, subject, html_body, text_body):
        self.calls += 1
        return ProviderResult(success=True)


class _Auth:
    async def get_contact_info(self, user_id):
        return {"email": "recipient@example.invalid", "phone": None}


def _settings(*, push: bool, session_check: bool | None = None) -> Settings:
    # M-A Phase 1: push is delivered only with DEVICE_REGISTRATION_SESSION_CHECK_ENABLED on as well; "on" here
    # means both, unless a test sets `session_check` itself.
    return Settings(
        FRONTEND_BASE_URL="https://app.example.com",
        NOTIFICATION_RETRY_BACKOFF_SECONDS=_BACKOFF,
        NOTIFICATIONS_PUSH_ENABLED=push,
        DEVICE_REGISTRATION_SESSION_CHECK_ENABLED=push if session_check is None else session_check,
    )


def _rules_engine(session, *, push: bool, session_check: bool | None = None) -> RulesEngineService:
    return RulesEngineService(
        settings=_settings(push=push, session_check=session_check),
        rule_repo=NotificationRuleRepository(session),
        template_repo=NotificationTemplateRepository(session),
        template_version_repo=NotificationTemplateVersionRepository(session),
        delivery_repo=NotificationDeliveryRepository(session),
        preference_repo=NotificationPreferenceRepository(session),
        device_token_repo=DeviceTokenRepository(session),
    )


def _dispatcher(
    session, *, push: bool, push_provider: _Push, email: _Email | None = None, session_check: bool | None = None
) -> DeliveryDispatchService:
    return DeliveryDispatchService(
        settings=_settings(push=push, session_check=session_check),
        delivery_repo=NotificationDeliveryRepository(session),
        version_repo=NotificationTemplateVersionRepository(session),
        auth_client=_Auth(),
        email_provider=email or _Email(),
        in_app_provider=DatabaseInAppProvider(in_app_repo=InAppNotificationRepository(session)),
        device_token_repo=DeviceTokenRepository(session),
        push_providers={Platform.IOS: push_provider, Platform.ANDROID: push_provider, Platform.WEB: push_provider},
    )


def _event(user_id: uuid.UUID) -> WorkflowStepFailedEvent:
    return WorkflowStepFailedEvent(
        workflow_execution_id=str(uuid.uuid4()), automation_id=str(uuid.uuid4()), user_id=str(user_id),
        workflow_id=str(uuid.uuid4()), workflow_version=1, step_order=1, step_type="SEND_DM",
        error_message="boom", attempts=1, will_retry=False,
    )


async def _seed_templates(session, key: str, channels, *, tier=PreferenceTier.OPTIONAL) -> dict[Channel, uuid.UUID]:
    versions = {}
    for channel in channels:
        template = await NotificationTemplateRepository(session).create(
            NotificationTemplate(
                notification_key=key, channel=channel, name="E1", category=TemplateCategory.AUTOMATION,
                preference_tier=tier,
            )
        )
        version = await NotificationTemplateVersionRepository(session).create(
            NotificationTemplateVersion(
                template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
                content=_CONTENT[channel], created_by=uuid.uuid4(),
            )
        )
        versions[channel] = version.id
    return versions


async def _seed_event_rule(session, key: str, *, tier=PreferenceTier.OPTIONAL) -> None:
    channels = (Channel.EMAIL, Channel.IN_APP, Channel.PUSH)
    await _seed_templates(session, key, channels, tier=tier)
    await NotificationRuleRepository(session).create(
        NotificationRule(
            notification_key=key, trigger_type=TriggerType.EVENT, trigger_source="workflow_step.failed",
            channels=[c.value for c in channels], enabled=True,
        )
    )


async def _device(session, user_id: uuid.UUID, platform=Platform.IOS) -> DeviceToken:
    token = DeviceToken(
        user_id=user_id, platform=platform, device_id=f"e1-{uuid.uuid4().hex[:8]}",
        credential={"device_token": "ab" * 32}, is_valid=True,
    )
    session.add(token)
    await session.flush()
    return token


async def _rows(session, user_id: uuid.UUID, key: str) -> dict[Channel, list[NotificationDelivery]]:
    rows = list(
        await session.scalars(
            select(NotificationDelivery).where(
                NotificationDelivery.recipient_user_id == user_id, NotificationDelivery.notification_key == key
            )
        )
    )
    grouped: dict[Channel, list[NotificationDelivery]] = {}
    for row in rows:
        grouped.setdefault(row.channel, []).append(row)
    return grouped


# --- configuration ---------------------------------------------------------------------------


async def test_push_delivery_is_off_by_default(monkeypatch):
    monkeypatch.delenv("NOTIFICATIONS_PUSH_ENABLED", raising=False)
    assert Settings.model_fields["notifications_push_enabled"].default is False
    assert Settings(_env_file=None).notifications_push_enabled is False


async def test_push_delivery_switch_reads_its_environment_variable(monkeypatch):
    monkeypatch.setenv("NOTIFICATIONS_PUSH_ENABLED", "true")
    assert Settings(_env_file=None).notifications_push_enabled is True
    monkeypatch.setenv("NOTIFICATIONS_PUSH_ENABLED", "false")
    assert Settings(_env_file=None).notifications_push_enabled is False


# --- rules engine: nothing is queued while off -------------------------------------------------


async def test_off_writes_every_push_row_suppressed_and_leaves_email_and_in_app_pending(db_session):
    key = f"e1_off_{uuid.uuid4().hex[:8]}"
    await _seed_event_rule(db_session, key)
    user_id = uuid.uuid4()
    tokens = {(await _device(db_session, user_id, Platform.IOS)).id, (await _device(db_session, user_id, Platform.ANDROID)).id}

    await _rules_engine(db_session, push=False).handle_event(_event(user_id))

    rows = await _rows(db_session, user_id, key)
    assert {r.device_token_id for r in rows[Channel.PUSH]} == tokens  # one row per device, as before
    for row in rows[Channel.PUSH]:
        assert row.status == DeliveryStatus.SUPPRESSED
        assert row.last_error == PUSH_DISABLED_REASON
        assert row.next_retry_at is None
    for channel in (Channel.EMAIL, Channel.IN_APP):
        assert [(r.status, r.last_error) for r in rows[channel]] == [(DeliveryStatus.PENDING, None)]


async def test_off_suppresses_mandatory_push_too(db_session):
    key = f"e1_mandatory_{uuid.uuid4().hex[:8]}"
    await _seed_event_rule(db_session, key, tier=PreferenceTier.MANDATORY)
    user_id = uuid.uuid4()
    await _device(db_session, user_id)

    await _rules_engine(db_session, push=False).handle_event(_event(user_id))

    rows = await _rows(db_session, user_id, key)
    assert [(r.status, r.last_error) for r in rows[Channel.PUSH]] == [(DeliveryStatus.SUPPRESSED, PUSH_DISABLED_REASON)]
    assert [r.status for r in rows[Channel.EMAIL]] == [DeliveryStatus.PENDING]
    assert [r.status for r in rows[Channel.IN_APP]] == [DeliveryStatus.PENDING]


async def test_on_queues_push_exactly_as_before_and_still_honours_preferences(db_session):
    key = f"e1_on_{uuid.uuid4().hex[:8]}"
    await _seed_event_rule(db_session, key)
    user_on, user_opted_out = uuid.uuid4(), uuid.uuid4()
    await _device(db_session, user_on)
    await _device(db_session, user_opted_out)
    db_session.add(NotificationPreference(user_id=user_opted_out, optional_channels={"push": False}))
    await db_session.flush()
    engine = _rules_engine(db_session, push=True)

    await engine.handle_event(_event(user_on))
    await engine.handle_event(_event(user_opted_out))

    assert [(r.status, r.last_error) for r in (await _rows(db_session, user_on, key))[Channel.PUSH]] == [
        (DeliveryStatus.PENDING, None)
    ]
    # A preference suppression looks exactly as it did before the switch existed: no reason stored.
    assert [(r.status, r.last_error) for r in (await _rows(db_session, user_opted_out, key))[Channel.PUSH]] == [
        (DeliveryStatus.SUPPRESSED, None)
    ]


async def test_switching_on_later_sends_no_backlog_for_an_event_handled_while_off(db_session):
    key = f"e1_backlog_{uuid.uuid4().hex[:8]}"
    await _seed_event_rule(db_session, key)
    user_id = uuid.uuid4()
    await _device(db_session, user_id)
    event = _event(user_id)

    await _rules_engine(db_session, push=False).handle_event(event)
    await _rules_engine(db_session, push=True).handle_event(event)  # redelivery after the switch went on

    rows = await _rows(db_session, user_id, key)
    assert [(r.status, r.last_error) for r in rows[Channel.PUSH]] == [(DeliveryStatus.SUPPRESSED, PUSH_DISABLED_REASON)]


async def test_off_covers_campaign_push(db_session):
    key = f"e1_campaign_{uuid.uuid4().hex[:8]}"
    await _seed_templates(db_session, key, (Channel.IN_APP, Channel.PUSH))
    campaign = NotificationCampaign(
        name="E1", notification_key=key, channels=["IN_APP", "PUSH"], created_by=uuid.uuid4(),
        idempotency_key=f"e1-{uuid.uuid4().hex}",
    )
    db_session.add(campaign)
    await db_session.flush()
    user_id = uuid.uuid4()
    await _device(db_session, user_id)

    await _rules_engine(db_session, push=False).dispatch_campaign_batch(
        campaign_id=campaign.id, notification_key=key, channels=["IN_APP", "PUSH"], recipient_user_ids=[user_id]
    )

    rows = await _rows(db_session, user_id, key)
    assert [(r.status, r.last_error) for r in rows[Channel.PUSH]] == [(DeliveryStatus.SUPPRESSED, PUSH_DISABLED_REASON)]
    assert [r.status for r in rows[Channel.IN_APP]] == [DeliveryStatus.PENDING]


async def test_the_four_enabled_phase0_rules_are_all_covered_and_stay_enabled(db_session):
    rules = {
        rule.notification_key: rule
        for rule in await db_session.scalars(
            select(NotificationRule).where(NotificationRule.notification_key.in_(_PHASE0_ENABLED_RULES))
        )
    }
    assert set(rules) == set(_PHASE0_ENABLED_RULES)
    before = {key: (rule.enabled, list(rule.channels), rule.updated_at) for key, rule in rules.items()}
    for key, (enabled, channels, _) in before.items():
        assert enabled is True and "PUSH" in channels, key

    engine = _rules_engine(db_session, push=False)
    users = {}
    for key in _PHASE0_ENABLED_RULES:
        user_id = uuid.uuid4()
        users[key] = user_id
        await _device(db_session, user_id)
        if key == "workflow_failed":
            await engine.handle_event(_event(user_id))
        else:
            hit = ScheduledCheckHit(user_id=user_id, dedup_key=f"e1:{key}:{user_id}", variables={})
            assert await engine.handle_scheduled_check(check_name=key, hits=[hit]) == 1

    for key, user_id in users.items():
        rows = await _rows(db_session, user_id, key)
        assert [(r.status, r.last_error) for r in rows[Channel.PUSH]] == [
            (DeliveryStatus.SUPPRESSED, PUSH_DISABLED_REASON)
        ], key
        assert [r.status for r in rows[Channel.EMAIL]] == [DeliveryStatus.PENDING], key
        assert [r.status for r in rows[Channel.IN_APP]] == [DeliveryStatus.PENDING], key

    for key, rule in rules.items():
        await db_session.refresh(rule)
        assert (rule.enabled, list(rule.channels), rule.updated_at) == before[key], key


# --- dispatcher: no provider call while off ----------------------------------------------------


async def _pending_push(session, *, attempts: int = 0, next_retry_at=None) -> tuple[NotificationDelivery, DeviceToken]:
    key = f"e1_dispatch_{uuid.uuid4().hex[:8]}"
    versions = await _seed_templates(session, key, (Channel.PUSH,))
    token = await _device(session, uuid.uuid4())
    delivery = await NotificationDeliveryRepository(session).create_if_not_duplicate(
        NotificationDelivery(
            notification_key=key, channel=Channel.PUSH, recipient_user_id=token.user_id,
            template_version_id=versions[Channel.PUSH], triggering_event_id=str(uuid.uuid4()), variables={"n": "1"},
            device_token_id=token.id, status=DeliveryStatus.PENDING, attempts=attempts, next_retry_at=next_retry_at,
        )
    )
    # Claimed before any other PENDING row in the database.
    delivery.created_at = datetime(2001, 1, 1, tzinfo=timezone.utc)
    await session.flush()
    return delivery, token


async def test_off_dispatch_suppresses_a_pending_push_without_any_provider_or_token_change(db_session):
    delivery, token = await _pending_push(db_session)
    provider = _Push()

    await _dispatcher(db_session, push=False, push_provider=provider).dispatch_batch(channel=Channel.PUSH, limit=1)

    await db_session.refresh(delivery)
    await db_session.refresh(token)
    assert provider.calls == 0
    assert delivery.status == DeliveryStatus.SUPPRESSED
    assert delivery.last_error == PUSH_DISABLED_REASON
    assert delivery.attempts == 0  # no attempt was made
    assert delivery.next_retry_at is None and delivery.sent_at is None and delivery.provider is None
    assert token.is_valid is True and token.last_used_at is None


async def test_off_dispatch_stops_a_push_that_was_waiting_for_a_retry(db_session):
    delivery, _ = await _pending_push(
        db_session, attempts=1, next_retry_at=datetime.now(timezone.utc) - timedelta(minutes=1)
    )
    provider = _Push()

    await _dispatcher(db_session, push=False, push_provider=provider).dispatch_batch(channel=Channel.PUSH, limit=1)

    await db_session.refresh(delivery)
    assert provider.calls == 0
    assert (delivery.status, delivery.attempts, delivery.next_retry_at) == (DeliveryStatus.SUPPRESSED, 1, None)


async def test_a_push_suppressed_by_the_switch_is_terminal(db_session):
    delivery, _ = await _pending_push(db_session)
    provider = _Push()
    await _dispatcher(db_session, push=False, push_provider=provider).dispatch_batch(channel=Channel.PUSH, limit=1)

    # Not dispatchable once the switch goes on, and an admin cannot retry it.
    await _dispatcher(db_session, push=True, push_provider=provider).dispatch_batch(channel=Channel.PUSH, limit=1)
    await db_session.refresh(delivery)
    assert delivery.status == DeliveryStatus.SUPPRESSED
    with pytest.raises(ConflictException):
        await NotificationDeliveryService(delivery_repo=NotificationDeliveryRepository(db_session)).retry(delivery.id)
    assert provider.calls == 0


async def test_on_dispatch_sends_push_as_before(db_session):
    delivery, token = await _pending_push(db_session)
    provider = _Push()

    await _dispatcher(db_session, push=True, push_provider=provider).dispatch_batch(channel=Channel.PUSH, limit=1)

    await db_session.refresh(delivery)
    await db_session.refresh(token)
    assert provider.calls == 1
    assert (delivery.status, delivery.attempts, delivery.provider, delivery.last_error) == (
        DeliveryStatus.SENT, 1, "apns", None
    )
    assert token.last_used_at is not None


# --- dispatch worker, real committed transactions: email and in-app unaffected ------------------


@pytest.fixture
def run_tag():
    return f"e1w_{uuid.uuid4().hex[:10]}"


@pytest_asyncio.fixture
async def worker_cleanup(run_tag):
    yield
    async with database.session_scope() as session:
        keys = select(NotificationTemplate.notification_key).where(NotificationTemplate.notification_key.like(f"{run_tag}%"))
        await session.execute(delete(InAppNotification).where(InAppNotification.notification_key.in_(keys)))
        await session.execute(delete(NotificationDelivery).where(NotificationDelivery.notification_key.in_(keys)))
        template_ids = select(NotificationTemplate.id).where(NotificationTemplate.notification_key.like(f"{run_tag}%"))
        await session.execute(delete(NotificationTemplateVersion).where(NotificationTemplateVersion.template_id.in_(template_ids)))
        await session.execute(delete(NotificationTemplate).where(NotificationTemplate.notification_key.like(f"{run_tag}%")))
        await session.execute(delete(DeviceToken).where(DeviceToken.device_id.like(f"{run_tag}%")))
    await database.dispose()


async def test_worker_with_push_off_sends_email_and_in_app_and_suppresses_push(monkeypatch, run_tag, worker_cleanup):
    ids: dict[Channel, uuid.UUID] = {}
    async with database.session_scope() as session:
        for channel in (Channel.EMAIL, Channel.IN_APP, Channel.PUSH):
            key = f"{run_tag}_{channel.value.lower()}"
            versions = await _seed_templates(session, key, (channel,))
            user_id = uuid.uuid4()
            token_id = None
            if channel == Channel.PUSH:
                token = DeviceToken(
                    user_id=user_id, platform=Platform.ANDROID, device_id=f"{run_tag}_device",
                    credential={"registration_token": f"{run_tag}-" + "x" * 30},
                )
                session.add(token)
                await session.flush()
                token_id = token.id
            delivery = NotificationDelivery(
                notification_key=key, channel=channel, recipient_user_id=user_id, template_version_id=versions[channel],
                triggering_event_id=f"{run_tag}-{channel.value}", variables={"n": "1"}, status=DeliveryStatus.PENDING,
                device_token_id=token_id,
            )
            session.add(delivery)
            await session.flush()
            delivery.created_at = datetime(2001, 1, 1, tzinfo=timezone.utc)
            ids[channel] = delivery.id

    push, email = _Push(), _Email()

    def factory(session):
        # The default settings: the switch is off unless configured.
        return DeliveryDispatchService(
            settings=Settings(_env_file=None, NOTIFICATION_RETRY_BACKOFF_SECONDS=_BACKOFF),
            delivery_repo=NotificationDeliveryRepository(session),
            version_repo=NotificationTemplateVersionRepository(session),
            auth_client=_Auth(), email_provider=email,
            in_app_provider=DatabaseInAppProvider(in_app_repo=InAppNotificationRepository(session)),
            device_token_repo=DeviceTokenRepository(session),
            push_providers={Platform.ANDROID: push},
        )

    monkeypatch.delenv("NOTIFICATIONS_PUSH_ENABLED", raising=False)
    monkeypatch.setattr(worker, "get_delivery_dispatch_service", factory)

    for channel in (Channel.PUSH, Channel.EMAIL, Channel.IN_APP):
        assert await worker._dispatch_channel(channel, batch_size=1, restricted=set()) == 1

    async with database.session_scope() as session:
        rows = {r.channel: r for r in await session.scalars(select(NotificationDelivery).where(NotificationDelivery.id.in_(ids.values())))}
        in_app = list(await session.scalars(select(InAppNotification).where(InAppNotification.delivery_id == ids[Channel.IN_APP])))
    assert push.calls == 0
    assert (rows[Channel.PUSH].status, rows[Channel.PUSH].last_error) == (DeliveryStatus.SUPPRESSED, PUSH_DISABLED_REASON)
    assert email.calls == 1 and rows[Channel.EMAIL].status == DeliveryStatus.SENT
    assert rows[Channel.IN_APP].status == DeliveryStatus.SENT and len(in_app) == 1


# --- admin retry of a FAILED delivery -----------------------------------------------------------

_FAILED_AT = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _snapshot(delivery: NotificationDelivery) -> dict:
    """Every column of the row, to prove a refused retry changed nothing."""
    return {attr.key: getattr(delivery, attr.key) for attr in sa_inspect(NotificationDelivery).column_attrs}


async def _failed(session, channel: Channel) -> NotificationDelivery:
    """A delivery that exhausted its retries, as the dispatcher leaves it."""
    user_id, token_id = uuid.uuid4(), None
    if channel == Channel.PUSH:
        token = await _device(session, user_id)
        token_id = token.id
    delivery = await NotificationDeliveryRepository(session).create_if_not_duplicate(
        NotificationDelivery(
            notification_key=f"e1_retry_{uuid.uuid4().hex[:8]}", channel=channel, recipient_user_id=user_id,
            triggering_event_id=str(uuid.uuid4()), variables={"n": "1"}, device_token_id=token_id,
            status=DeliveryStatus.FAILED, attempts=5, provider="apns" if channel == Channel.PUSH else None,
            last_error="exhausted", failed_at=_FAILED_AT,
        )
    )
    await session.flush()
    return delivery


@pytest.mark.parametrize("kwargs", [{}, {"push_enabled": False}], ids=["not-passed", "off"])
async def test_off_admin_retry_of_a_failed_push_is_refused_and_leaves_the_row_unchanged(db_session, kwargs):
    delivery = await _failed(db_session, Channel.PUSH)
    before = _snapshot(delivery)
    provider = _Push()

    with pytest.raises(ConflictException) as refused:
        await NotificationDeliveryService(delivery_repo=NotificationDeliveryRepository(db_session), **kwargs).retry(
            delivery.id
        )
    await db_session.flush()
    # A dispatch tick afterwards does not touch it either: it is still FAILED, never PENDING or SUPPRESSED.
    await _dispatcher(db_session, push=False, push_provider=provider).dispatch_batch(channel=Channel.PUSH, limit=1)
    await db_session.refresh(delivery)

    assert refused.value.status_code == 409
    assert refused.value.message == PUSH_RETRY_DISABLED_MESSAGE
    assert _snapshot(delivery) == before
    assert (delivery.status, delivery.attempts, delivery.last_error, delivery.failed_at) == (
        DeliveryStatus.FAILED, 5, "exhausted", _FAILED_AT
    )
    assert provider.calls == 0


async def test_off_retry_of_a_push_that_is_not_failed_keeps_the_existing_conflict(db_session):
    delivery, _ = await _pending_push(db_session)

    with pytest.raises(ConflictException) as refused:
        await NotificationDeliveryService(delivery_repo=NotificationDeliveryRepository(db_session)).retry(delivery.id)

    assert refused.value.message == "Only FAILED deliveries can be retried (current status: PENDING)"


async def test_on_admin_retry_of_a_failed_push_requeues_it_as_before(db_session):
    delivery = await _failed(db_session, Channel.PUSH)
    token_id = delivery.device_token_id

    await NotificationDeliveryService(delivery_repo=NotificationDeliveryRepository(db_session), push_enabled=True).retry(
        delivery.id
    )
    await db_session.flush()
    await db_session.refresh(delivery)

    assert (delivery.status, delivery.attempts, delivery.next_retry_at, delivery.last_error, delivery.failed_at) == (
        DeliveryStatus.PENDING, 0, None, None, None
    )
    assert delivery.device_token_id == token_id


@pytest.mark.parametrize("push_enabled", [False, True], ids=["push-off", "push-on"])
@pytest.mark.parametrize("channel", [Channel.EMAIL, Channel.IN_APP])
async def test_email_and_in_app_retry_is_unchanged_by_the_switch(db_session, channel, push_enabled):
    delivery = await _failed(db_session, channel)

    await NotificationDeliveryService(
        delivery_repo=NotificationDeliveryRepository(db_session), push_enabled=push_enabled
    ).retry(delivery.id)
    await db_session.flush()
    await db_session.refresh(delivery)

    assert (delivery.status, delivery.attempts, delivery.next_retry_at, delivery.last_error, delivery.failed_at) == (
        DeliveryStatus.PENDING, 0, None, None, None
    )


# Over HTTP, through the real route and dependency wiring (`deps.settings`), with committed rows.


@pytest_asyncio.fixture
async def retry_cleanup(run_tag):
    yield
    async with database.session_scope() as session:
        await session.execute(delete(NotificationDelivery).where(NotificationDelivery.notification_key.like(f"{run_tag}%")))
    await database.dispose()


async def _commit_failed_push(run_tag: str) -> tuple[str, str]:
    recipient = uuid.uuid4()
    async with database.session_scope() as session:
        delivery = NotificationDelivery(
            notification_key=f"{run_tag}_retry", channel=Channel.PUSH, recipient_user_id=recipient,
            triggering_event_id=f"{run_tag}-retry", status=DeliveryStatus.FAILED, attempts=5, provider="fcm",
            last_error="exhausted", failed_at=_FAILED_AT,
        )
        session.add(delivery)
        await session.flush()
        delivery_id = str(delivery.id)
    await database.dispose()
    return delivery_id, str(recipient)


async def _committed_snapshot(delivery_id: str) -> dict:
    async with database.session_scope() as session:
        snapshot = _snapshot(await session.get(NotificationDelivery, uuid.UUID(delivery_id)))
    await database.dispose()
    return snapshot


def _admin_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {deps.settings.admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": str(uuid.uuid4()),
    }


async def test_off_retry_endpoint_answers_409_and_leaves_the_push_failed(monkeypatch, run_tag, retry_cleanup):
    monkeypatch.setattr(deps.settings, "notifications_push_enabled", False)
    delivery_id, recipient = await _commit_failed_push(run_tag)
    before = await _committed_snapshot(delivery_id)

    with TestClient(fastapi_app) as client:
        response = client.post(f"/api/v1/internal/deliveries/{delivery_id}/retry", headers=_admin_headers())

    body = response.json()
    assert response.status_code == 409
    assert body["success"] is False
    assert body["message"] == PUSH_RETRY_DISABLED_MESSAGE
    assert body["errors"] == [{"code": "CONFLICT", "message": PUSH_RETRY_DISABLED_MESSAGE}]
    # Safe: names the switch, not the delivery or its recipient.
    assert delivery_id not in response.text and recipient not in response.text
    assert await _committed_snapshot(delivery_id) == before


async def test_on_retry_endpoint_requeues_a_failed_push(monkeypatch, run_tag, retry_cleanup):
    monkeypatch.setattr(deps.settings, "notifications_push_enabled", True)
    monkeypatch.setattr(deps.settings, "device_registration_session_check_enabled", True)
    delivery_id, _ = await _commit_failed_push(run_tag)

    with TestClient(fastapi_app) as client:
        response = client.post(f"/api/v1/internal/deliveries/{delivery_id}/retry", headers=_admin_headers())

    assert response.status_code == 200
    assert (response.json()["data"]["status"], response.json()["data"]["attempts"]) == ("PENDING", 0)
    after = await _committed_snapshot(delivery_id)
    assert (after["status"], after["attempts"], after["last_error"], after["failed_at"]) == (
        DeliveryStatus.PENDING, 0, None, None
    )


# --- M-A Phase 1: NOTIFICATIONS_PUSH_ENABLED alone does not start push ------------------------------------------


async def test_push_switch_without_the_session_check_writes_push_rows_suppressed(db_session):
    key = f"ma_off_{uuid.uuid4().hex[:8]}"
    await _seed_event_rule(db_session, key)
    user_id = uuid.uuid4()
    await _device(db_session, user_id, Platform.ANDROID)

    await _rules_engine(db_session, push=True, session_check=False).handle_event(_event(user_id))

    rows = await _rows(db_session, user_id, key)
    assert [(r.status, r.last_error) for r in rows[Channel.PUSH]] == [(DeliveryStatus.SUPPRESSED, PUSH_DISABLED_REASON)]
    for channel in (Channel.EMAIL, Channel.IN_APP):
        assert [r.status for r in rows[channel]] == [DeliveryStatus.PENDING]


async def test_push_switch_without_the_session_check_never_calls_a_provider(db_session):
    delivery, _ = await _pending_push(db_session)
    provider = _Push()

    await _dispatcher(db_session, push=True, session_check=False, push_provider=provider).dispatch_batch(
        channel=Channel.PUSH, limit=1
    )

    await db_session.refresh(delivery)
    assert provider.calls == 0
    assert (delivery.status, delivery.last_error) == (DeliveryStatus.SUPPRESSED, PUSH_DISABLED_REASON)


async def test_push_switch_without_the_session_check_refuses_an_admin_retry(monkeypatch, run_tag, retry_cleanup):
    monkeypatch.setattr(deps.settings, "notifications_push_enabled", True)
    monkeypatch.setattr(deps.settings, "device_registration_session_check_enabled", False)
    delivery_id, _ = await _commit_failed_push(run_tag)
    before = await _committed_snapshot(delivery_id)

    with TestClient(fastapi_app) as client:
        response = client.post(f"/api/v1/internal/deliveries/{delivery_id}/retry", headers=_admin_headers())

    assert response.status_code == 409
    assert await _committed_snapshot(delivery_id) == before
