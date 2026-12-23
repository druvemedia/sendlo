"""R2: real-time signals against the real migrated schema (and a real Redis for the end-to-end cases).

- The dispatch worker announces `notification.created` only after the row's transaction has committed, only for a
  row it actually created (not a re-run's duplicate, not a rolled-back or quarantined row), and a failing publisher
  never fails delivery.
- `notification.created` on Redis carries the id only: never the title, body or link.
- Mark-read / mark-all-read through `InAppNotificationService` publish ids and counts after the change is committed;
  another user's notification is neither changed nor announced.

Worker tests use REAL committed transactions (the worker opens its own `database.session_scope()`), like
`test_unified_notifications_phase0_worker.py`, and remove what they create.
"""

import asyncio
import json
import re
import time
import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

import app.workers.notification_dispatch_worker as worker
from app.core.config import Settings, get_settings
from app.db.session import database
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
from app.repositories.notification_template_repository import NotificationTemplateRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository
from app.services import notification_realtime as rt
from app.services.delivery_dispatch_service import DeliveryDispatchService
from app.services.in_app_notification_service import InAppNotificationService
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.redis import RedisClient

_TITLE = "Payment failed for your Growth plan"
_BODY = "Card ending 4242 was declined"
_CONTENT = {"title": _TITLE, "body": _BODY, "action_url": "/billing"}
_DB_INDEX = re.compile(r"(/)(\d+)$")


def _redis_url() -> str:
    url = get_settings().redis_url
    return _DB_INDEX.sub(r"\g<1>15", url) if _DB_INDEX.search(url) else f"{url.rstrip('/')}/15"


@pytest.fixture
def run_tag():
    return f"r2_{uuid.uuid4().hex[:10]}"


@pytest_asyncio.fixture
async def cleanup(run_tag):
    yield
    async with database.session_scope() as session:
        await session.execute(delete(InAppNotification).where(InAppNotification.notification_key.like(f"{run_tag}%")))
        await session.execute(delete(NotificationDelivery).where(NotificationDelivery.notification_key.like(f"{run_tag}%")))
        template_ids = select(NotificationTemplate.id).where(NotificationTemplate.notification_key.like(f"{run_tag}%"))
        await session.execute(delete(NotificationTemplateVersion).where(NotificationTemplateVersion.template_id.in_(template_ids)))
        await session.execute(delete(NotificationTemplate).where(NotificationTemplate.notification_key.like(f"{run_tag}%")))
    await database.dispose()


async def _seed_in_app_delivery(run_tag: str) -> tuple[uuid.UUID, uuid.UUID]:
    """One committed PENDING in-app delivery; returns (delivery id, recipient user id)."""
    async with database.session_scope() as session:
        template = await NotificationTemplateRepository(session).create(
            NotificationTemplate(
                notification_key=run_tag, channel=Channel.IN_APP, name="R2", category=TemplateCategory.BILLING,
                preference_tier=PreferenceTier.OPTIONAL,
            )
        )
        version = await NotificationTemplateVersionRepository(session).create(
            NotificationTemplateVersion(
                template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
                content=_CONTENT, created_by=uuid.uuid4(),
            )
        )
        user_id = uuid.uuid4()
        delivery = NotificationDelivery(
            notification_key=run_tag, channel=Channel.IN_APP, recipient_user_id=user_id,
            template_version_id=version.id, triggering_event_id=f"{run_tag}-1", variables={},
            status=DeliveryStatus.PENDING,
        )
        session.add(delivery)
        await session.flush()
        delivery.created_at = datetime(2001, 1, 1, tzinfo=timezone.utc)
        return delivery.id, user_id


class _Email:
    async def send(self, **kwargs):
        return ProviderResult(success=True)


class _Auth:
    async def get_contact_info(self, user_id):
        return None


class _RaisingInApp:
    async def send(self, **kwargs):
        raise RuntimeError("boom")


def _use_dispatch(monkeypatch, *, in_app_provider_factory=None):
    def factory(session):
        return DeliveryDispatchService(
            settings=Settings(_env_file=None, NOTIFICATION_RETRY_BACKOFF_SECONDS=[0, 60, 300, 1800, 7200]),
            delivery_repo=NotificationDeliveryRepository(session),
            version_repo=NotificationTemplateVersionRepository(session),
            auth_client=_Auth(), email_provider=_Email(),
            in_app_provider=(in_app_provider_factory or (lambda s: DatabaseInAppProvider(in_app_repo=InAppNotificationRepository(s))))(session),
            device_token_repo=DeviceTokenRepository(session),
            push_providers={Platform.ANDROID: None},
        )

    monkeypatch.setattr(worker, "get_delivery_dispatch_service", factory)


class _CommitCheckingPublisher:
    """Records each `notification_created` and checks, from a NEW session, that the row is already committed."""

    enabled = True

    def __init__(self, *, raise_on_publish=False):
        self.created = []
        self.committed_at_publish = []
        self._raise = raise_on_publish

    async def notification_created(self, *, user_id, notification_id):
        async with database.session_scope() as session:
            row = await session.get(InAppNotification, notification_id)
        self.committed_at_publish.append(row is not None and row.user_id == user_id)
        self.created.append((user_id, notification_id))
        if self._raise:
            raise ConnectionError("redis down")
        return True


@pytest.mark.asyncio
async def test_the_worker_announces_a_created_notification_after_commit(monkeypatch, run_tag, cleanup):
    delivery_id, user_id = await _seed_in_app_delivery(run_tag)
    publisher = _CommitCheckingPublisher()
    monkeypatch.setattr(worker, "get_realtime_publisher", lambda: publisher)
    _use_dispatch(monkeypatch)

    assert await worker._dispatch_channel(Channel.IN_APP, batch_size=1, restricted=set()) == 1

    async with database.session_scope() as session:
        row = await session.scalar(select(InAppNotification).where(InAppNotification.delivery_id == delivery_id))
    assert publisher.created == [(user_id, row.id)]
    assert publisher.committed_at_publish == [True]

    # Nothing new: nothing announced.
    assert await worker._dispatch_channel(Channel.IN_APP, batch_size=1, restricted=set()) == 0
    assert len(publisher.created) == 1


@pytest.mark.asyncio
async def test_a_re_run_that_finds_the_row_already_written_announces_nothing(monkeypatch, run_tag, cleanup):
    delivery_id, user_id = await _seed_in_app_delivery(run_tag)
    async with database.session_scope() as session:
        # An earlier attempt wrote the row, then died before marking the delivery SENT.
        session.add(InAppNotification(user_id=user_id, notification_key=run_tag, delivery_id=delivery_id, title="t", body="b"))
    publisher = _CommitCheckingPublisher()
    monkeypatch.setattr(worker, "get_realtime_publisher", lambda: publisher)
    _use_dispatch(monkeypatch)

    assert await worker._dispatch_channel(Channel.IN_APP, batch_size=1, restricted=set()) == 1
    assert publisher.created == []


@pytest.mark.asyncio
async def test_a_failed_dispatch_announces_nothing(monkeypatch, run_tag, cleanup):
    delivery_id, _ = await _seed_in_app_delivery(run_tag)
    publisher = _CommitCheckingPublisher()
    monkeypatch.setattr(worker, "get_realtime_publisher", lambda: publisher)
    _use_dispatch(monkeypatch, in_app_provider_factory=lambda s: _RaisingInApp())

    assert await worker._dispatch_channel(Channel.IN_APP, batch_size=1, restricted=set()) == 1
    async with database.session_scope() as session:
        delivery = await session.get(NotificationDelivery, delivery_id)
    assert delivery.status == DeliveryStatus.FAILED  # quarantined
    assert publisher.created == []


@pytest.mark.asyncio
async def test_a_failing_publisher_never_fails_delivery(monkeypatch, run_tag, cleanup):
    delivery_id, _ = await _seed_in_app_delivery(run_tag)
    publisher = _CommitCheckingPublisher(raise_on_publish=True)
    monkeypatch.setattr(worker, "get_realtime_publisher", lambda: publisher)
    _use_dispatch(monkeypatch)

    assert await worker._dispatch_channel(Channel.IN_APP, batch_size=1, restricted=set()) == 1
    async with database.session_scope() as session:
        delivery = await session.get(NotificationDelivery, delivery_id)
        rows = list(await session.scalars(select(InAppNotification).where(InAppNotification.delivery_id == delivery_id)))
    assert delivery.status == DeliveryStatus.SENT
    assert len(rows) == 1
    assert len(publisher.created) == 1


@pytest.mark.asyncio
async def test_the_worker_with_the_switch_off_opens_no_redis(monkeypatch, run_tag, cleanup):
    await _seed_in_app_delivery(run_tag)

    def no_redis():
        raise AssertionError("no Redis connection while the switch is off")

    off = rt.NotificationRealtimePublisher(enabled=False, redis_provider=no_redis, timeout_seconds=1, cooldown_seconds=0)
    monkeypatch.setattr(worker, "get_realtime_publisher", lambda: off)
    _use_dispatch(monkeypatch)
    assert await worker._dispatch_channel(Channel.IN_APP, batch_size=1, restricted=set()) == 1


# --- end to end through a real Redis ------------------------------------------------------------------------------


async def _subscribe(user_id: uuid.UUID):
    client = RedisClient(_redis_url())
    pubsub = client.client.pubsub()
    await pubsub.subscribe(rt.user_channel(user_id))
    await pubsub.get_message(timeout=1.0)  # the subscribe confirmation
    return client, pubsub


async def _next_message(pubsub, timeout=3.0) -> str | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.2)
        if message and message["type"] == "message":
            return message["data"]
    return None


async def _close(client, pubsub):
    await pubsub.aclose()
    await client.close()


def _real_publisher(client: RedisClient) -> rt.NotificationRealtimePublisher:
    return rt.NotificationRealtimePublisher(
        enabled=True, redis_provider=lambda: client, timeout_seconds=2, cooldown_seconds=0
    )


@pytest.mark.asyncio
async def test_created_event_on_redis_carries_the_id_only(monkeypatch, run_tag, cleanup):
    delivery_id, user_id = await _seed_in_app_delivery(run_tag)
    client, pubsub = await _subscribe(user_id)
    try:
        publisher = _real_publisher(client)
        monkeypatch.setattr(worker, "get_realtime_publisher", lambda: publisher)
        _use_dispatch(monkeypatch)
        assert await worker._dispatch_channel(Channel.IN_APP, batch_size=1, restricted=set()) == 1
        raw = await _next_message(pubsub)
    finally:
        await _close(client, pubsub)

    async with database.session_scope() as session:
        row = await session.scalar(select(InAppNotification).where(InAppNotification.delivery_id == delivery_id))
    assert row.title == _TITLE  # the notification itself is complete in the database...
    assert json.loads(raw) == {"event": "notification.created", "data": {"id": str(row.id)}}
    for secret in (_TITLE, _BODY, "/billing", run_tag, str(user_id)):  # ...and none of it is on the wire
        assert secret not in raw


@pytest.mark.asyncio
async def test_mark_read_and_mark_all_read_publish_after_commit(db_session):
    user_id = uuid.uuid4()
    repo = InAppNotificationRepository(db_session)
    rows = []
    for i in range(3):
        n = InAppNotification(user_id=user_id, notification_key="r2_read", delivery_id=None, title=_TITLE, body=_BODY)
        db_session.add(n)
        rows.append(n)
    await db_session.flush()

    client, pubsub = await _subscribe(user_id)
    try:
        service = InAppNotificationService(in_app_repo=repo, realtime=_real_publisher(client), commit=db_session.commit)
        await service.mark_read(user_id=user_id, notification_id=rows[0].id)
        first = await _next_message(pubsub)
        # Marking it again changes nothing and announces nothing.
        await service.mark_read(user_id=user_id, notification_id=rows[0].id)
        assert await service.mark_all_read(user_id) == 2
        second = await _next_message(pubsub)
        # Another user's notification: not found, not announced.
        with pytest.raises(NotFoundException):
            await service.mark_read(user_id=uuid.uuid4(), notification_id=rows[1].id)
        assert await _next_message(pubsub, timeout=0.5) is None
    finally:
        await _close(client, pubsub)

    assert json.loads(first) == {"event": "notification.read", "data": {"ids": [str(rows[0].id)]}}
    assert json.loads(second) == {"event": "notification.read_all", "data": {"marked_read": 2}}
    for raw in (first, second):
        assert _TITLE not in raw and _BODY not in raw


@pytest.mark.asyncio
async def test_mark_read_with_the_switch_off_publishes_nothing(db_session):
    user_id = uuid.uuid4()
    n = InAppNotification(user_id=user_id, notification_key="r2_off", delivery_id=None, title=_TITLE, body=_BODY)
    db_session.add(n)
    await db_session.flush()
    client, pubsub = await _subscribe(user_id)
    try:
        off = rt.NotificationRealtimePublisher(
            enabled=False, redis_provider=lambda: client, timeout_seconds=1, cooldown_seconds=0
        )
        service = InAppNotificationService(
            in_app_repo=InAppNotificationRepository(db_session), realtime=off, commit=db_session.commit
        )
        await service.mark_read(user_id=user_id, notification_id=n.id)
        assert await service.mark_all_read(user_id) == 0
        assert await _next_message(pubsub, timeout=0.5) is None
    finally:
        await _close(client, pubsub)
    assert n.is_read is True
