"""Unified Notifications Phase 0 — dispatch worker reliability, against the
real migrated schema with REAL committed transactions (the worker opens its
own `database.session_scope()` per row, which is the behaviour under test).
Providers are in-process fakes: nothing is sent. Each test removes the rows
it created.

Covers: per-row transactions, a raising provider quarantining only its own
row, an email never re-sent because another channel failed, two concurrent
workers never sending a row twice (FOR UPDATE SKIP LOCKED), and the worker
loop surviving a failing tick.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

import app.workers.notification_dispatch_worker as worker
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

pytestmark = pytest.mark.asyncio

_CONTENT = {
    Channel.EMAIL: {"subject": "S {{n}}", "blocks": [{"type": "text", "text": "{{n}}"}]},
    Channel.IN_APP: {"title": "T {{n}}", "body": "B", "action_url": "/billing"},
    Channel.PUSH: {"title": "T {{n}}", "body": "B", "deep_link": "sendlo://billing"},
}


class _Auth:
    async def get_contact_info(self, user_id):
        return {"email": f"{user_id}@example.invalid", "phone": None}


class _Email:
    def __init__(self, *, raise_for: set[str] | None = None, delay: float = 0.0) -> None:
        self.sent: list[str] = []
        self._raise_for = raise_for or set()
        self._delay = delay

    async def send(self, *, to, subject, html_body, text_body):
        if self._delay:
            await asyncio.sleep(self._delay)
        if to.split("@")[0] in self._raise_for:
            raise RuntimeError("provider blew up")
        self.sent.append(to)
        return ProviderResult(success=True)


class _Push:
    def __init__(self, *, exc: Exception | None = None) -> None:
        self.calls = 0
        self._exc = exc

    async def send(self, *, credential, title, body, data):
        self.calls += 1
        if self._exc is not None:
            raise self._exc
        return ProviderResult(success=True)


@pytest.fixture
def run_tag():
    return f"p0w_{uuid.uuid4().hex[:10]}"


@pytest_asyncio.fixture(autouse=True)
async def _cleanup(run_tag):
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


async def _seed(run_tag: str, channel: Channel, n: int, *, with_device: bool = False) -> list[uuid.UUID]:
    """n committed PENDING rows of `channel` (one recipient each), created in the past so they are
    claimed before anything else in the database."""
    key = f"{run_tag}_{channel.value.lower()}"
    ids = []
    async with database.session_scope() as session:
        template = NotificationTemplate(
            notification_key=key, channel=channel, name="p0", category=TemplateCategory.AUTOMATION,
            preference_tier=PreferenceTier.OPTIONAL,
        )
        session.add(template)
        await session.flush()
        version = NotificationTemplateVersion(
            template_id=template.id, version_number=1, status=TemplateVersionStatus.PUBLISHED,
            content=_CONTENT[channel], created_by=uuid.uuid4(),
        )
        session.add(version)
        await session.flush()
        for i in range(n):
            user_id = uuid.uuid4()
            device_token_id = None
            if with_device:
                token = DeviceToken(
                    user_id=user_id, platform=Platform.ANDROID, device_id=f"{run_tag}_{i}",
                    credential={"registration_token": f"{run_tag}-{i}-" + "x" * 30},
                )
                session.add(token)
                await session.flush()
                device_token_id = token.id
            delivery = NotificationDelivery(
                notification_key=key, channel=channel, recipient_user_id=user_id, template_version_id=version.id,
                triggering_event_id=f"{run_tag}-{i}", variables={"n": str(i)}, status=DeliveryStatus.PENDING,
                device_token_id=device_token_id,
            )
            session.add(delivery)
            await session.flush()
            delivery.created_at = datetime(2001, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=i)
            ids.append(delivery.id)
    return ids


def _patch_factory(monkeypatch, *, email: _Email, push: _Push | None = None) -> None:
    def factory(session):
        return DeliveryDispatchService(
            settings=Settings(NOTIFICATION_RETRY_BACKOFF_SECONDS=[0, 60, 300, 1800, 7200], NOTIFICATIONS_PUSH_ENABLED=True, DEVICE_REGISTRATION_SESSION_CHECK_ENABLED=True),
            delivery_repo=NotificationDeliveryRepository(session),
            version_repo=NotificationTemplateVersionRepository(session),
            auth_client=_Auth(), email_provider=email,
            in_app_provider=DatabaseInAppProvider(in_app_repo=InAppNotificationRepository(session)),
            device_token_repo=DeviceTokenRepository(session),
            push_providers={Platform.ANDROID: push or _Push()},
        )

    monkeypatch.setattr(worker, "get_delivery_dispatch_service", factory)


async def _rows(ids):
    async with database.session_scope() as session:
        rows = list(await session.scalars(select(NotificationDelivery).where(NotificationDelivery.id.in_(ids))))
    return {r.id: r for r in rows}


async def test_a_raising_provider_quarantines_only_its_own_row(monkeypatch, run_tag):
    ids = await _seed(run_tag, Channel.EMAIL, 3)
    rows = await _rows(ids)
    poison_user = str(rows[ids[1]].recipient_user_id)
    email = _Email(raise_for={poison_user})
    _patch_factory(monkeypatch, email=email)

    handled = await worker._dispatch_channel(Channel.EMAIL, batch_size=3, restricted=set())

    after = await _rows(ids)
    assert handled == 3
    assert after[ids[0]].status == DeliveryStatus.SENT
    assert after[ids[2]].status == DeliveryStatus.SENT
    assert after[ids[1]].status == DeliveryStatus.FAILED
    assert after[ids[1]].last_error == "quarantined: unexpected RuntimeError during dispatch"
    assert after[ids[1]].attempts == 1


async def test_a_failing_push_neither_rolls_back_in_app_nor_resends_email(monkeypatch, run_tag):
    email_ids = await _seed(run_tag, Channel.EMAIL, 1)
    in_app_ids = await _seed(run_tag, Channel.IN_APP, 1)
    push_ids = await _seed(run_tag, Channel.PUSH, 1, with_device=True)
    email = _Email()
    push = _Push(exc=ValueError("malformed key"))
    _patch_factory(monkeypatch, email=email, push=push)

    first = await worker._dispatch_tick(batch_size=10)
    second = await worker._dispatch_tick(batch_size=10)  # nothing left of ours to send

    after = await _rows(email_ids + in_app_ids + push_ids)
    assert after[email_ids[0]].status == DeliveryStatus.SENT
    assert after[in_app_ids[0]].status == DeliveryStatus.SENT
    assert after[push_ids[0]].status == DeliveryStatus.FAILED
    assert after[push_ids[0]].last_error == "quarantined: unexpected ValueError during dispatch"
    assert len(email.sent) == 1, "the email must not be sent again because the push failed"
    assert push.calls == 1, "a quarantined row is not retried automatically"
    assert first >= 3 and second >= 0
    async with database.session_scope() as session:
        in_app = list(await session.scalars(select(InAppNotification).where(InAppNotification.delivery_id == in_app_ids[0])))
    assert len(in_app) == 1


async def test_two_concurrent_workers_send_each_row_exactly_once(monkeypatch, run_tag):
    ids = await _seed(run_tag, Channel.EMAIL, 20)
    email = _Email(delay=0.02)  # keep each row's transaction open long enough to overlap
    _patch_factory(monkeypatch, email=email)

    handled = await asyncio.gather(
        worker._dispatch_channel(Channel.EMAIL, batch_size=50, restricted=set()),
        worker._dispatch_channel(Channel.EMAIL, batch_size=50, restricted=set()),
    )

    after = await _rows(ids)
    ours = {f"{r.recipient_user_id}@example.invalid" for r in after.values()}
    sent_ours = [to for to in email.sent if to in ours]
    assert all(r.status == DeliveryStatus.SENT for r in after.values())
    assert len(sent_ours) == 20 and len(set(sent_ours)) == 20, "no row may be sent twice"
    assert all(r.attempts == 1 for r in after.values())
    assert handled[0] > 0 and handled[1] > 0, "both workers took part"


async def test_a_row_left_pending_is_not_reclaimed_within_the_same_tick(monkeypatch, run_tag):
    ids = await _seed(run_tag, Channel.EMAIL, 1)
    calls = {"n": 0}

    async def leave_pending(self, delivery):  # e.g. the purged-subject branch, which returns without a status change
        calls["n"] += 1

    monkeypatch.setattr(DeliveryDispatchService, "dispatch_claimed", leave_pending)
    _patch_factory(monkeypatch, email=_Email())

    await worker._dispatch_channel(Channel.EMAIL, batch_size=50, restricted=set())

    assert calls["n"] == 1
    assert (await _rows(ids))[ids[0]].status == DeliveryStatus.PENDING


async def test_the_tick_survives_a_failing_channel(monkeypatch, run_tag):
    ids = await _seed(run_tag, Channel.IN_APP, 1)
    real = worker._dispatch_channel

    async def flaky(channel, **kwargs):
        if channel == Channel.EMAIL:
            raise ConnectionError("database went away")
        return await real(channel, **kwargs)

    monkeypatch.setattr(worker, "_dispatch_channel", flaky)
    _patch_factory(monkeypatch, email=_Email())

    await worker._dispatch_tick(batch_size=10)

    assert (await _rows(ids))[ids[0]].status == DeliveryStatus.SENT
