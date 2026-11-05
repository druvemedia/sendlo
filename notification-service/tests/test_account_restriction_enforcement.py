"""Sendlo V1.1 §5.7 — notification-service never notifies an end user who
has an open account-deletion request, and with UNKNOWN restriction state it
holds every end-user delivery (admin-recipient rows still go). Restricted
rows are excluded IN the query and left PENDING (untouched). Gate stubbed;
it is integration-tested in review-service."""

import pytest

from app.models.enums import Channel, DeliveryStatus
from app.providers.base import ProviderResult
from app.services import delivery_dispatch_service
from tests.test_delivery_dispatch_service import (
    _dispatch_service,
    _FakeAuthServiceClient,
    _FakeEmailProvider,
    _make_pending_delivery,
)

pytestmark = pytest.mark.asyncio


class StubGate:
    def __init__(self, restricted):
        self._restricted = restricted

    async def restricted_set(self):
        return self._restricted


async def _run(db_session, monkeypatch, gate):
    restricted = await _make_pending_delivery(db_session)
    free = await _make_pending_delivery(db_session)
    monkeypatch.setattr(delivery_dispatch_service, "restriction_gate", gate(restricted.recipient_user_id))
    provider = _FakeEmailProvider(result=ProviderResult(success=True))
    service = _dispatch_service(db_session, auth_client=_FakeAuthServiceClient(), email_provider=provider)
    await service.dispatch_batch(channel=Channel.EMAIL, limit=500)
    await db_session.refresh(restricted)
    await db_session.refresh(free)
    return restricted, free


async def test_restricted_recipient_is_not_notified_and_stays_pending(db_session, monkeypatch):
    restricted, free = await _run(db_session, monkeypatch, lambda uid: StubGate({str(uid)}))
    assert restricted.status == DeliveryStatus.PENDING and restricted.attempts == 0
    assert free.status == DeliveryStatus.SENT


async def test_unknown_restriction_state_holds_every_end_user_delivery(db_session, monkeypatch):
    restricted, free = await _run(db_session, monkeypatch, lambda uid: StubGate(None))
    assert restricted.status == DeliveryStatus.PENDING and free.status == DeliveryStatus.PENDING
    assert restricted.attempts == 0 and free.attempts == 0
