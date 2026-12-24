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
from app.models.device_token import DeviceToken
from app.models.enums import Channel, DeliveryStatus, PreferenceTier, Platform, TemplateCategory, TemplateVersionStatus
from app.models.notification_delivery import NotificationDelivery
from app.models.notification_template import NotificationTemplate
from app.models.notification_template_version import NotificationTemplateVersion
from app.providers.base import ProviderResult
from app.providers.in_app import DatabaseInAppProvider
from app.repositories.device_token_repository import DeviceTokenRepository
from app.repositories.in_app_notification_repository import InAppNotificationRepository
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


class _FakePushProvider:
    def __init__(self, *, result: ProviderResult) -> None:
        self._result = result
        self.sent: list[dict] = []

    async def send(self, *, credential, title, body, data):
        self.sent.append({"credential": credential, "title": title, "body": body, "data": data})
        return self._result


def _settings() -> Settings:
    # Push switched on: these tests cover push delivery itself. The switch (off by default) is tested in
    # test_unified_notifications_phase2_push_switch.py; email and in-app ignore it.
    return Settings(NOTIFICATION_RETRY_BACKOFF_SECONDS=[0, 60, 300, 1800, 7200], NOTIFICATIONS_PUSH_ENABLED=True, DEVICE_REGISTRATION_SESSION_CHECK_ENABLED=True)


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


def _dispatch_service(
    db_session, *, auth_client, email_provider, in_app_provider=None, push_providers=None
) -> DeliveryDispatchService:
    return DeliveryDispatchService(
        settings=_settings(),
        delivery_repo=NotificationDeliveryRepository(db_session),
        version_repo=NotificationTemplateVersionRepository(db_session),
        auth_client=auth_client,
        email_provider=email_provider,
        in_app_provider=in_app_provider or DatabaseInAppProvider(in_app_repo=InAppNotificationRepository(db_session)),
        device_token_repo=DeviceTokenRepository(db_session),
        push_providers=push_providers or {},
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


# ----------------------------------------------------------------------
# IN_APP channel (Gate 3) — same dispatch pipeline, `_dispatch_one` gains
# one more branch, not a parallel code path.
# ----------------------------------------------------------------------
async def _make_pending_in_app_delivery(db_session, *, recipient_user_id=None) -> NotificationDelivery:
    key = f"test_in_app_key_{uuid.uuid4().hex[:8]}"
    template = await NotificationTemplateRepository(db_session).create(
        NotificationTemplate(
            notification_key=key, channel=Channel.IN_APP, name="Test",
            category=TemplateCategory.AUTOMATION, preference_tier=PreferenceTier.OPTIONAL,
        )
    )
    version = await NotificationTemplateVersionRepository(db_session).create(
        NotificationTemplateVersion(
            template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
            content={"title": "Hi {{name}}", "body": "{{msg}}", "icon": "warning", "action_url": None},
            created_by=uuid.uuid4(),
        )
    )
    return await NotificationDeliveryRepository(db_session).create_if_not_duplicate(
        NotificationDelivery(
            notification_key=key, channel=Channel.IN_APP, recipient_user_id=recipient_user_id or uuid.uuid4(),
            template_version_id=version.id, triggering_event_id=str(uuid.uuid4()),
            variables={"name": "Ada", "msg": "hello"}, status=DeliveryStatus.PENDING,
        )
    )


async def test_in_app_dispatch_marks_sent_and_creates_notification(db_session):
    recipient = uuid.uuid4()
    delivery = await _make_pending_in_app_delivery(db_session, recipient_user_id=recipient)
    service = _dispatch_service(db_session, auth_client=_FakeAuthServiceClient(), email_provider=_FakeEmailProvider(result=ProviderResult(success=True)))

    dispatched = await service.dispatch_batch(channel=Channel.IN_APP, limit=10)

    assert dispatched == 1
    await db_session.refresh(delivery)
    assert delivery.status == DeliveryStatus.SENT
    assert delivery.provider == "database"

    items, total = await InAppNotificationRepository(db_session).list_page_for_user(user_id=recipient, offset=0, limit=10)
    assert total == 1
    assert items[0].title == "Hi Ada"
    assert items[0].body == "hello"
    assert items[0].delivery_id == delivery.id


async def test_in_app_dispatch_does_not_call_auth_service(db_session):
    """IN_APP is keyed by user_id directly — no recipient-contact
    resolution needed, unlike EMAIL."""
    delivery = await _make_pending_in_app_delivery(db_session)
    auth_client = _FakeAuthServiceClient()
    service = _dispatch_service(db_session, auth_client=auth_client, email_provider=_FakeEmailProvider(result=ProviderResult(success=True)))

    await service.dispatch_batch(channel=Channel.IN_APP, limit=10)

    assert auth_client.calls == 0


async def test_in_app_dispatch_is_idempotent_if_redispatched(db_session):
    """Simulates the exact crash-and-retry scenario the Gate 3 unique
    index protects against: dispatching the SAME already-processed
    delivery again must never create a second in-app row."""
    recipient = uuid.uuid4()
    delivery = await _make_pending_in_app_delivery(db_session, recipient_user_id=recipient)
    service = _dispatch_service(db_session, auth_client=_FakeAuthServiceClient(), email_provider=_FakeEmailProvider(result=ProviderResult(success=True)))
    await service.dispatch_batch(channel=Channel.IN_APP, limit=10)

    # Force it back to PENDING (as a manual retry would) and dispatch again.
    delivery.status = DeliveryStatus.PENDING
    delivery.attempts = 0
    await db_session.flush()
    await service.dispatch_batch(channel=Channel.IN_APP, limit=10)

    _, total = await InAppNotificationRepository(db_session).list_page_for_user(user_id=recipient, offset=0, limit=10)
    assert total == 1


async def test_in_app_dispatch_with_no_recipient_user_id_is_permanent_failure(db_session):
    key = f"test_in_app_no_recipient_{uuid.uuid4().hex[:8]}"
    template = await NotificationTemplateRepository(db_session).create(
        NotificationTemplate(
            notification_key=key, channel=Channel.IN_APP, name="Test",
            category=TemplateCategory.AUTOMATION, preference_tier=PreferenceTier.OPTIONAL,
        )
    )
    version = await NotificationTemplateVersionRepository(db_session).create(
        NotificationTemplateVersion(
            template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
            content={"title": "t", "body": "b"}, created_by=uuid.uuid4(),
        )
    )
    delivery = await NotificationDeliveryRepository(db_session).create_if_not_duplicate(
        NotificationDelivery(
            notification_key=key, channel=Channel.IN_APP, recipient_user_id=None,
            recipient_admin_user_id=uuid.uuid4(), template_version_id=version.id,
            triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.PENDING,
        )
    )
    service = _dispatch_service(db_session, auth_client=_FakeAuthServiceClient(), email_provider=_FakeEmailProvider(result=ProviderResult(success=True)))

    await service.dispatch_batch(channel=Channel.IN_APP, limit=10)

    await db_session.refresh(delivery)
    assert delivery.status == DeliveryStatus.FAILED


async def test_email_dispatch_unaffected_by_in_app_channel_addition(db_session):
    """Existing Gate 2 EMAIL behavior must be untouched — dispatching
    IN_APP deliveries never picks up or interferes with EMAIL ones."""
    email_delivery = await _make_pending_delivery(db_session)
    in_app_delivery = await _make_pending_in_app_delivery(db_session)
    provider = _FakeEmailProvider(result=ProviderResult(success=True))
    service = _dispatch_service(db_session, auth_client=_FakeAuthServiceClient(), email_provider=provider)

    email_dispatched = await service.dispatch_batch(channel=Channel.EMAIL, limit=10)

    assert email_dispatched == 1
    assert len(provider.sent) == 1
    await db_session.refresh(email_delivery)
    await db_session.refresh(in_app_delivery)
    assert email_delivery.status == DeliveryStatus.SENT
    assert in_app_delivery.status == DeliveryStatus.PENDING  # untouched by the EMAIL-only sweep


# ----------------------------------------------------------------------
# PUSH channel (Gate 5) — same dispatch pipeline, `_dispatch_one` gains
# one more branch, not a parallel code path. Unlike EMAIL/IN_APP, PUSH
# rows carry a `device_token_id` and route to one of three per-platform
# providers (plan §8/§12) — mocked here the same way `_FakeEmailProvider`
# stands in for real SMTP.
# ----------------------------------------------------------------------
async def _make_device_token(db_session, *, user_id=None, platform=Platform.IOS, is_valid=True) -> DeviceToken:
    token = DeviceToken(
        user_id=user_id or uuid.uuid4(), platform=platform, device_id=f"device-{uuid.uuid4().hex[:8]}",
        credential={"device_token": "abc123"}, is_valid=is_valid,
    )
    db_session.add(token)
    await db_session.flush()
    return token


async def _make_pending_push_delivery(db_session, *, device_token: DeviceToken) -> NotificationDelivery:
    key = f"test_push_key_{uuid.uuid4().hex[:8]}"
    template = await NotificationTemplateRepository(db_session).create(
        NotificationTemplate(
            notification_key=key, channel=Channel.PUSH, name="Test",
            category=TemplateCategory.AUTOMATION, preference_tier=PreferenceTier.OPTIONAL,
        )
    )
    version = await NotificationTemplateVersionRepository(db_session).create(
        NotificationTemplateVersion(
            template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
            content={"title": "Hi {{name}}", "body": "{{msg}}", "deep_link": None, "image_url": None},
            created_by=uuid.uuid4(),
        )
    )
    return await NotificationDeliveryRepository(db_session).create_if_not_duplicate(
        NotificationDelivery(
            notification_key=key, channel=Channel.PUSH, recipient_user_id=device_token.user_id,
            template_version_id=version.id, triggering_event_id=str(uuid.uuid4()),
            variables={"name": "Ada", "msg": "hello"}, device_token_id=device_token.id, status=DeliveryStatus.PENDING,
        )
    )


async def test_push_dispatch_success_marks_sent_with_provider_name(db_session):
    device_token = await _make_device_token(db_session, platform=Platform.IOS)
    delivery = await _make_pending_push_delivery(db_session, device_token=device_token)
    push_provider = _FakePushProvider(result=ProviderResult(success=True, provider_message_id="msg-1"))
    service = _dispatch_service(
        db_session, auth_client=_FakeAuthServiceClient(),
        email_provider=_FakeEmailProvider(result=ProviderResult(success=True)),
        push_providers={Platform.IOS: push_provider},
    )

    dispatched = await service.dispatch_batch(channel=Channel.PUSH, limit=10)

    assert dispatched == 1
    await db_session.refresh(delivery)
    assert delivery.status == DeliveryStatus.SENT
    assert delivery.provider == "apns"
    assert delivery.provider_message_id == "msg-1"
    assert push_provider.sent[0]["title"] == "Hi Ada"
    assert push_provider.sent[0]["body"] == "hello"
    assert push_provider.sent[0]["credential"] == {"device_token": "abc123"}


async def test_push_dispatch_retryable_failure_keeps_pending_and_does_not_invalidate_token(db_session):
    device_token = await _make_device_token(db_session, platform=Platform.ANDROID)
    delivery = await _make_pending_push_delivery(db_session, device_token=device_token)
    push_provider = _FakePushProvider(result=ProviderResult(success=False, error="quota exceeded", retryable=True))
    service = _dispatch_service(
        db_session, auth_client=_FakeAuthServiceClient(),
        email_provider=_FakeEmailProvider(result=ProviderResult(success=True)),
        push_providers={Platform.ANDROID: push_provider},
    )

    await service.dispatch_batch(channel=Channel.PUSH, limit=10)

    await db_session.refresh(delivery)
    assert delivery.status == DeliveryStatus.PENDING
    assert delivery.next_retry_at is not None
    await db_session.refresh(device_token)
    assert device_token.is_valid is True  # a transient failure must never invalidate the token


async def test_push_dispatch_permanent_failure_invalidates_device_token(db_session):
    device_token = await _make_device_token(db_session, platform=Platform.WEB)
    delivery = await _make_pending_push_delivery(db_session, device_token=device_token)
    push_provider = _FakePushProvider(result=ProviderResult(success=False, error="410 Gone", retryable=False))
    service = _dispatch_service(
        db_session, auth_client=_FakeAuthServiceClient(),
        email_provider=_FakeEmailProvider(result=ProviderResult(success=True)),
        push_providers={Platform.WEB: push_provider},
    )

    await service.dispatch_batch(channel=Channel.PUSH, limit=10)

    await db_session.refresh(delivery)
    assert delivery.status == DeliveryStatus.FAILED
    await db_session.refresh(device_token)
    assert device_token.is_valid is False  # plan §12: provider-confirmed invalid token gets flagged


async def test_push_dispatch_with_already_invalid_device_token_never_calls_provider(db_session):
    device_token = await _make_device_token(db_session, is_valid=False)
    delivery = await _make_pending_push_delivery(db_session, device_token=device_token)
    push_provider = _FakePushProvider(result=ProviderResult(success=True))  # would succeed if called
    service = _dispatch_service(
        db_session, auth_client=_FakeAuthServiceClient(),
        email_provider=_FakeEmailProvider(result=ProviderResult(success=True)),
        push_providers={Platform.IOS: push_provider},
    )

    await service.dispatch_batch(channel=Channel.PUSH, limit=10)

    await db_session.refresh(delivery)
    assert delivery.status == DeliveryStatus.FAILED
    assert push_provider.sent == []  # never reached — already-invalid token short-circuits


async def test_push_dispatch_with_no_provider_wired_for_platform_is_retryable(db_session):
    device_token = await _make_device_token(db_session, platform=Platform.WEB)
    delivery = await _make_pending_push_delivery(db_session, device_token=device_token)
    service = _dispatch_service(
        db_session, auth_client=_FakeAuthServiceClient(),
        email_provider=_FakeEmailProvider(result=ProviderResult(success=True)),
        push_providers={},  # nothing wired for WEB
    )

    await service.dispatch_batch(channel=Channel.PUSH, limit=10)

    await db_session.refresh(delivery)
    assert delivery.status == DeliveryStatus.PENDING
    assert delivery.next_retry_at is not None


async def test_email_and_in_app_dispatch_unaffected_by_push_channel_addition(db_session):
    """Existing Gate 2/3 behavior must be untouched — dispatching PUSH
    deliveries never picks up or interferes with EMAIL/IN_APP ones."""
    email_delivery = await _make_pending_delivery(db_session)
    in_app_delivery = await _make_pending_in_app_delivery(db_session)
    device_token = await _make_device_token(db_session)
    push_delivery = await _make_pending_push_delivery(db_session, device_token=device_token)
    provider = _FakeEmailProvider(result=ProviderResult(success=True))
    service = _dispatch_service(db_session, auth_client=_FakeAuthServiceClient(), email_provider=provider)

    email_dispatched = await service.dispatch_batch(channel=Channel.EMAIL, limit=10)

    assert email_dispatched == 1
    await db_session.refresh(email_delivery)
    await db_session.refresh(in_app_delivery)
    await db_session.refresh(push_delivery)
    assert email_delivery.status == DeliveryStatus.SENT
    assert in_app_delivery.status == DeliveryStatus.PENDING
    assert push_delivery.status == DeliveryStatus.PENDING  # untouched by the EMAIL-only sweep
