"""`DeliveryDispatchService` — render + provider-send + the retry/backoff
state machine (plan §13). `AuthServiceClient`/`EmailProvider` are faked
(hand-rolled stubs, not mocks) so these tests exercise the real state
machine against the real migrated schema without a real SMTP server or a
real auth-service call.
"""

import uuid
from datetime import datetime, timezone

import pytest

from app.core.config import Settings
from app.models.enums import Channel, DeliveryStatus, PreferenceTier, TemplateCategory, TemplateVersionStatus
from app.models.notification_delivery import NotificationDelivery
from app.models.notification_template import NotificationTemplate
from app.models.notification_template_version import NotificationTemplateVersion
from app.providers.base import ProviderResult
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_template_repository import NotificationTemplateRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository
from app.services.delivery_dispatch_service import DeliveryDispatchService

pytestmark = pytest.mark.asyncio


class _FakeAuthServiceClient:
    def __init__(self, *, email: str | None = "fan@example.com") -> None:
        self._email = email
        self.calls = 0

    async def get_contact_info(self, user_id):
        self.calls += 1
        if self._email is None:
            return None
        return {"email": self._email, "phone": None}


class _FakeEmailProvider:
    def __init__(self, *, result: ProviderResult) -> None:
        self._result = result
        self.sent: list[dict] = []

    async def send(self, *, to, subject, html_body, text_body):
        self.sent.append({"to": to, "subject": subject})
        return self._result


def _settings() -> Settings:
    return Settings(NOTIFICATION_RETRY_BACKOFF_SECONDS=[0, 60, 300, 1800, 7200])


async def _make_pending_delivery(db_session) -> NotificationDelivery:
    # A fresh key per call — this helper is invoked multiple times within
    # a single test (`test_dispatch_batch_respects_limit`), and templates
    # created directly via the repository (bypassing service-layer
    # validation, so `{{name}}`/`{{msg}}` need no allowlist entry here)
    # still can't collide with `uq_notification_templates_key_channel`.
    key = f"test_dispatch_key_{uuid.uuid4().hex[:8]}"
    template = await NotificationTemplateRepository(db_session).create(
        NotificationTemplate(
            notification_key=key, channel=Channel.EMAIL, name="Test",
            category=TemplateCategory.AUTOMATION, preference_tier=PreferenceTier.OPTIONAL,
        )
    )
    version = await NotificationTemplateVersionRepository(db_session).create(
        NotificationTemplateVersion(
            template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
            content={"subject": "Hi {{name}}", "blocks": [{"type": "text", "text": "{{msg}}"}]},
            created_by=uuid.uuid4(),
        )
    )
    return await NotificationDeliveryRepository(db_session).create_if_not_duplicate(
        NotificationDelivery(
            notification_key=key, channel=Channel.EMAIL, recipient_user_id=uuid.uuid4(),
            template_version_id=version.id, triggering_event_id=str(uuid.uuid4()),
            variables={"name": "Ada", "msg": "hello"}, status=DeliveryStatus.PENDING,
        )
    )


def _dispatch_service(db_session, *, auth_client, email_provider) -> DeliveryDispatchService:
    return DeliveryDispatchService(
        settings=_settings(),
        delivery_repo=NotificationDeliveryRepository(db_session),
        version_repo=NotificationTemplateVersionRepository(db_session),
        auth_client=auth_client,
        email_provider=email_provider,
    )


async def test_successful_dispatch_marks_sent(db_session):
    delivery = await _make_pending_delivery(db_session)
    provider = _FakeEmailProvider(result=ProviderResult(success=True))
    service = _dispatch_service(db_session, auth_client=_FakeAuthServiceClient(), email_provider=provider)

    dispatched = await service.dispatch_batch(channel=Channel.EMAIL, limit=10)

    assert dispatched == 1
    await db_session.refresh(delivery)
    assert delivery.status == DeliveryStatus.SENT
    assert delivery.attempts == 1
    assert delivery.sent_at is not None
    assert provider.sent[0]["to"] == "fan@example.com"
    assert provider.sent[0]["subject"] == "Hi Ada"


async def test_transient_failure_schedules_retry_stays_pending(db_session):
    delivery = await _make_pending_delivery(db_session)
    provider = _FakeEmailProvider(result=ProviderResult(success=False, error="timeout", retryable=True))
    service = _dispatch_service(db_session, auth_client=_FakeAuthServiceClient(), email_provider=provider)

    await service.dispatch_batch(channel=Channel.EMAIL, limit=10)

    await db_session.refresh(delivery)
    assert delivery.status == DeliveryStatus.PENDING  # not FAILED — will retry
    assert delivery.attempts == 1
    assert delivery.next_retry_at is not None
    assert delivery.next_retry_at > datetime.now(timezone.utc)
    assert delivery.last_error == "timeout"


async def test_permanent_failure_marks_failed_immediately(db_session):
    delivery = await _make_pending_delivery(db_session)
    provider = _FakeEmailProvider(result=ProviderResult(success=False, error="bad recipient", retryable=False))
    service = _dispatch_service(db_session, auth_client=_FakeAuthServiceClient(), email_provider=provider)

    await service.dispatch_batch(channel=Channel.EMAIL, limit=10)

    await db_session.refresh(delivery)
    assert delivery.status == DeliveryStatus.FAILED
    assert delivery.attempts == 1
    assert delivery.next_retry_at is None
    assert delivery.failed_at is not None


async def test_exhausting_all_retries_eventually_marks_permanently_failed(db_session):
    delivery = await _make_pending_delivery(db_session)
    provider = _FakeEmailProvider(result=ProviderResult(success=False, error="still down", retryable=True))
    service = _dispatch_service(db_session, auth_client=_FakeAuthServiceClient(), email_provider=provider)

    # 5-attempt backoff schedule — force each attempt to be immediately
    # eligible by clearing `next_retry_at` between ticks (simulating time
    # having passed, rather than actually sleeping in a test).
    for _ in range(5):
        await service.dispatch_batch(channel=Channel.EMAIL, limit=10)
        await db_session.refresh(delivery)
        if delivery.status == DeliveryStatus.FAILED:
            break
        delivery.next_retry_at = None
        await db_session.flush()

    assert delivery.status == DeliveryStatus.FAILED
    assert delivery.attempts == 5


async def test_unresolvable_recipient_is_treated_as_retryable(db_session):
    delivery = await _make_pending_delivery(db_session)
    auth_client = _FakeAuthServiceClient(email=None)
    provider = _FakeEmailProvider(result=ProviderResult(success=True))  # never actually reached
    service = _dispatch_service(db_session, auth_client=auth_client, email_provider=provider)

    await service.dispatch_batch(channel=Channel.EMAIL, limit=10)

    await db_session.refresh(delivery)
    assert delivery.status == DeliveryStatus.PENDING
    assert delivery.attempts == 1
    assert provider.sent == []  # never called — resolution failed first
    assert delivery.next_retry_at is not None


async def test_missing_template_version_is_permanent_failure(db_session):
    delivery = await NotificationDeliveryRepository(db_session).create_if_not_duplicate(
        NotificationDelivery(
            notification_key="test_orphan_key", channel=Channel.EMAIL, recipient_user_id=uuid.uuid4(),
            template_version_id=None, triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.PENDING,
        )
    )
    provider = _FakeEmailProvider(result=ProviderResult(success=True))
    service = _dispatch_service(db_session, auth_client=_FakeAuthServiceClient(), email_provider=provider)

    await service.dispatch_batch(channel=Channel.EMAIL, limit=10)

    await db_session.refresh(delivery)
    assert delivery.status == DeliveryStatus.FAILED
    assert provider.sent == []


async def test_dispatch_batch_respects_limit(db_session):
    for _ in range(3):
        await _make_pending_delivery(db_session)
    provider = _FakeEmailProvider(result=ProviderResult(success=True))
    service = _dispatch_service(db_session, auth_client=_FakeAuthServiceClient(), email_provider=provider)

    dispatched = await service.dispatch_batch(channel=Channel.EMAIL, limit=2)

    assert dispatched == 2
