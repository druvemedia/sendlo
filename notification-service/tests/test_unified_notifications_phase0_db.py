"""Unified Notifications Phase 0 — database-backed rules (`db_session`, rolled
back after each test unless stated):

- one valid row per physical push token (across users and device ids), the
  unique index enforcing it, and the per-user device cap;
- `ON DELETE SET NULL` on deliveries → device tokens and in-app → deliveries;
- `last_used_at` / per-device APNs environment at dispatch;
- auth.security_event session revocation invalidating a user's devices;
- the DLQ regression: a phone-only `user.registered` (email = null) parses and
  is a no-op for this service.
"""

import uuid

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.db.session import database
from app.models.device_token import DeviceToken
from app.models.enums import Channel, DeliveryStatus, Platform, PreferenceTier, TemplateCategory, TemplateVersionStatus
from app.models.in_app_notification import InAppNotification
from app.models.notification_delivery import NotificationDelivery
from app.models.notification_template import NotificationTemplate
from app.models.notification_template_version import NotificationTemplateVersion
from app.providers.base import ProviderResult
from app.providers.in_app import DatabaseInAppProvider
from app.repositories.device_token_repository import DeviceTokenRepository
from app.repositories.in_app_notification_repository import InAppNotificationRepository
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository
from app.services.delivery_dispatch_service import DeliveryDispatchService
from app.services.device_token_service import DeviceTokenService
from app.workers import notification_event_consumer
from sendlo_shared.event_bus import EVENT_REGISTRY, AuthSecurityEvent

pytestmark = pytest.mark.asyncio

IOS = "ab" * 32


def _fcm(tag: str) -> str:
    return f"fcm:{tag}:" + "x" * 30


def _service(db_session, *, max_devices: int = 10) -> DeviceTokenService:
    return DeviceTokenService(
        device_token_repo=DeviceTokenRepository(db_session),
        settings=Settings(NOTIFICATION_MAX_DEVICES_PER_USER=max_devices),
    )


# ------------------------------------------------------------------ token ownership

async def test_a_token_registered_by_another_user_is_taken_from_the_previous_owner(db_session):
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    service = _service(db_session)
    token = _fcm(uuid.uuid4().hex)

    a = await service.register(user_id=user_a, platform=Platform.ANDROID, device_id="phone", credential={"registration_token": token})
    b = await service.register(user_id=user_b, platform=Platform.ANDROID, device_id="phone", credential={"registration_token": token})

    await db_session.refresh(a)
    assert a.is_valid is False, "the previous account must stop receiving this phone's pushes"
    assert b.is_valid is True and b.user_id == user_b
    repo = DeviceTokenRepository(db_session)
    assert await repo.list_valid_for_user(user_a) == []
    assert [t.id for t in await repo.list_valid_for_user(user_b)] == [b.id]


async def test_the_previous_owner_registering_again_takes_the_token_back(db_session):
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    service = _service(db_session)
    token = _fcm(uuid.uuid4().hex)
    a = await service.register(user_id=user_a, platform=Platform.ANDROID, device_id="p", credential={"registration_token": token})
    b = await service.register(user_id=user_b, platform=Platform.ANDROID, device_id="p", credential={"registration_token": token})
    a_again = await service.register(user_id=user_a, platform=Platform.ANDROID, device_id="p", credential={"registration_token": token})

    await db_session.refresh(b)
    assert a_again.id == a.id and a_again.is_valid is True
    assert b.is_valid is False


async def test_same_user_new_device_id_same_token_invalidates_the_old_row(db_session):
    user = uuid.uuid4()
    service = _service(db_session)
    old = await service.register(user_id=user, platform=Platform.IOS, device_id="install-1", credential={"device_token": IOS})
    new = await service.register(user_id=user, platform=Platform.IOS, device_id="install-2", credential={"device_token": IOS.upper()})

    await db_session.refresh(old)
    assert old.is_valid is False and new.is_valid is True
    assert old.token_hash == new.token_hash  # case-insensitive APNs token identity


async def test_the_unique_index_refuses_two_valid_rows_for_one_token(db_session):
    token_hash = uuid.uuid4().hex + uuid.uuid4().hex
    db_session.add(DeviceToken(user_id=uuid.uuid4(), platform=Platform.IOS, device_id="a", credential={}, token_hash=token_hash))
    await db_session.flush()
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                DeviceToken(user_id=uuid.uuid4(), platform=Platform.IOS, device_id="b", credential={}, token_hash=token_hash)
            )
            await db_session.flush()
    # An INVALID row with the same token is allowed (history is kept).
    db_session.add(
        DeviceToken(user_id=uuid.uuid4(), platform=Platform.IOS, device_id="c", credential={}, token_hash=token_hash, is_valid=False)
    )
    await db_session.flush()


async def test_registration_records_environment_app_version_and_last_seen(db_session):
    token = await _service(db_session).register(
        user_id=uuid.uuid4(), platform=Platform.IOS, device_id="d", credential={"device_token": IOS},
        apns_environment="production", app_version="1.0.1",
    )
    assert token.apns_environment == "production"
    assert token.app_version == "1.0.1"
    assert token.last_seen_at is not None
    assert token.token_hash is not None and len(token.token_hash) == 64


async def test_device_cap_removes_the_least_recently_seen_and_keeps_the_new_device(db_session):
    user = uuid.uuid4()
    service = _service(db_session, max_devices=3)
    created = []
    for i in range(4):
        created.append(
            await service.register(user_id=user, platform=Platform.ANDROID, device_id=f"d{i}", credential={"registration_token": _fcm(f"{user}-{i}")})
        )

    remaining = await DeviceTokenRepository(db_session).list_all_for_user(user)
    assert len(remaining) == 3
    assert {t.device_id for t in remaining} == {"d1", "d2", "d3"}, "d0 was seen least recently"


async def test_device_cap_removes_invalid_rows_before_valid_ones(db_session):
    user = uuid.uuid4()
    service = _service(db_session, max_devices=2)
    stale = await service.register(user_id=user, platform=Platform.ANDROID, device_id="stale", credential={"registration_token": _fcm(f"{user}-s")})
    await service.register(user_id=user, platform=Platform.ANDROID, device_id="old", credential={"registration_token": _fcm(f"{user}-o")})
    stale.is_valid = False  # a provider said this token is dead
    await db_session.flush()
    await service.register(user_id=user, platform=Platform.ANDROID, device_id="new", credential={"registration_token": _fcm(f"{user}-n")})

    remaining = {t.device_id for t in await DeviceTokenRepository(db_session).list_all_for_user(user)}
    assert remaining == {"old", "new"}


# ------------------------------------------------------------------ foreign keys

async def _template_version(db_session, channel: Channel, content: dict) -> NotificationTemplateVersion:
    template = NotificationTemplate(
        notification_key=f"p0db_{uuid.uuid4().hex[:8]}", channel=channel, name="p0",
        category=TemplateCategory.AUTOMATION, preference_tier=PreferenceTier.OPTIONAL,
    )
    db_session.add(template)
    await db_session.flush()
    version = NotificationTemplateVersion(
        template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED, content=content,
        created_by=uuid.uuid4(),
    )
    db_session.add(version)
    await db_session.flush()
    return version


async def test_unregistering_a_device_keeps_its_delivery_history(db_session):
    user = uuid.uuid4()
    service = _service(db_session)
    token = await service.register(user_id=user, platform=Platform.IOS, device_id="d", credential={"device_token": IOS})
    version = await _template_version(db_session, Channel.PUSH, {"title": "t", "body": "b"})
    delivery = NotificationDelivery(
        notification_key="k", channel=Channel.PUSH, recipient_user_id=user, template_version_id=version.id,
        device_token_id=token.id, status=DeliveryStatus.SENT,
    )
    db_session.add(delivery)
    await db_session.flush()

    await service.unregister(user_id=user, device_token_id=token.id)  # used to fail on the foreign key

    await db_session.refresh(delivery)
    assert delivery.device_token_id is None


async def test_deleting_a_delivery_record_keeps_the_in_app_notification(db_session):
    user = uuid.uuid4()
    version = await _template_version(db_session, Channel.IN_APP, {"title": "t", "body": "b"})
    delivery = NotificationDelivery(
        notification_key="k", channel=Channel.IN_APP, recipient_user_id=user, template_version_id=version.id,
        status=DeliveryStatus.SENT,
    )
    db_session.add(delivery)
    await db_session.flush()
    notification = InAppNotification(user_id=user, notification_key="k", delivery_id=delivery.id, title="t", body="b")
    db_session.add(notification)
    await db_session.flush()

    await db_session.execute(delete(NotificationDelivery).where(NotificationDelivery.id == delivery.id))
    await db_session.refresh(notification)
    assert notification.delivery_id is None


# ------------------------------------------------------------------ dispatch: last_used_at + APNs environment

class _RecordingPush:
    def __init__(self) -> None:
        self.credentials: list[dict] = []

    async def send(self, *, credential, title, body, data):
        self.credentials.append(credential)
        return ProviderResult(success=True)


async def test_push_dispatch_passes_the_device_environment_and_stamps_last_used(db_session):
    user = uuid.uuid4()
    token = await _service(db_session).register(
        user_id=user, platform=Platform.IOS, device_id="d", credential={"device_token": IOS}, apns_environment="production",
    )
    version = await _template_version(db_session, Channel.PUSH, {"title": "t", "body": "b", "deep_link": "sendlo://billing"})
    db_session.add(NotificationDelivery(
        notification_key="k", channel=Channel.PUSH, recipient_user_id=user, template_version_id=version.id,
        device_token_id=token.id, status=DeliveryStatus.PENDING,
    ))
    await db_session.flush()
    push = _RecordingPush()
    service = DeliveryDispatchService(
        settings=Settings(NOTIFICATIONS_PUSH_ENABLED=True, DEVICE_REGISTRATION_SESSION_CHECK_ENABLED=True), delivery_repo=NotificationDeliveryRepository(db_session),
        version_repo=NotificationTemplateVersionRepository(db_session), auth_client=None, email_provider=None,
        in_app_provider=DatabaseInAppProvider(in_app_repo=InAppNotificationRepository(db_session)),
        device_token_repo=DeviceTokenRepository(db_session), push_providers={Platform.IOS: push},
    )

    claimed = await service.claim_next(channel=Channel.PUSH, restricted_user_ids=set())
    while claimed is not None and claimed.device_token_id != token.id:  # skip unrelated rows in a shared DB
        claimed = await service.claim_next(channel=Channel.PUSH, restricted_user_ids=set(), exclude_ids={claimed.id})
    await service.dispatch_claimed(claimed)

    await db_session.refresh(token)
    assert push.credentials[-1] == {"device_token": IOS, "environment": "production"}
    assert token.last_used_at is not None
    assert token.credential == {"device_token": IOS}, "the stored credential is not modified"


# ------------------------------------------------------------------ consumer: session revocation + DLQ regression

async def _committed_tokens(user_id: uuid.UUID, n: int) -> None:
    async with database.session_scope() as session:
        for i in range(n):
            session.add(DeviceToken(
                user_id=user_id, platform=Platform.ANDROID, device_id=f"p0c-{i}",
                credential={"registration_token": _fcm(f"{user_id}-{i}")},
            ))


async def _committed_cleanup(user_ids) -> None:
    async with database.session_scope() as session:
        await session.execute(delete(DeviceToken).where(DeviceToken.user_id.in_(user_ids)))
    await database.dispose()


@pytest.mark.parametrize("action,invalidates", [
    ("SESSIONS_REVOKED", True), ("PHONE_CHANGED", True), ("LOGIN_FAILED", False), ("GOOGLE_LINKED", False),
])
async def test_session_ending_security_events_invalidate_the_users_devices(action, invalidates):
    user, other = uuid.uuid4(), uuid.uuid4()
    await _committed_tokens(user, 2)
    await _committed_tokens(other, 1)
    try:
        await notification_event_consumer.handle_event(AuthSecurityEvent(user_id=str(user), action=action))
        async with database.session_scope() as session:
            mine = list(await session.scalars(select(DeviceToken.is_valid).where(DeviceToken.user_id == user)))
            theirs = list(await session.scalars(select(DeviceToken.is_valid).where(DeviceToken.user_id == other)))
        assert mine == [not invalidates] * 2
        assert theirs == [True], "another user's devices are never touched"
    finally:
        await _committed_cleanup([user, other])


async def test_phone_only_user_registered_event_parses_and_is_a_no_op():
    """DLQ 2026-12-21 regression: auth-service publishes `user.registered` with `email: null` for a
    phone-only sign-up. The production notification image (built 2026-12-17) still required a
    string and dead-lettered it; the current shared-lib accepts it, and this service ignores it."""
    payload = {
        "event_id": str(uuid.uuid4()), "event_name": "user.registered", "occurred_at": "2026-12-21T15:26:31+00:00",
        "user_id": str(uuid.uuid4()), "email": None, "phone": "+910000000000",
    }
    event = EVENT_REGISTRY["user.registered"].model_validate(payload)
    assert event.email is None

    await notification_event_consumer.handle_event(event)  # must not raise

    async with database.session_scope() as session:
        rows = await session.scalar(
            select(NotificationDelivery.id).where(NotificationDelivery.triggering_event_id == payload["event_id"])
        )
    await database.dispose()
    assert rows is None


def test_every_bound_routing_key_has_an_event_schema():
    missing = [key for key in notification_event_consumer.ROUTING_KEYS if key not in EVENT_REGISTRY]
    assert missing == []
