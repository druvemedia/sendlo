"""Milestone 10: `InstagramOAuthService` publishes `InstagramStatusChangedEvent`
on connect and disconnect — the only way `instagram_status:{user_id}` in
Redis (owned/consumed by automation-service's `capability_cache_consumer`)
ever gets (re)populated. Run against the real (migrated) `instagram` schema
with a `FakeInstagramGraphClient` standing in for Meta.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import get_settings
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.oauth_service import InstagramOAuthService
from sendlo_shared.event_bus import BaseEvent, InstagramStatusChangedEvent
from tests.fake_graph_client import FakeInstagramGraphClient

pytestmark = pytest.mark.asyncio


class FakeEventPublisher:
    def __init__(self) -> None:
        self.published: list[BaseEvent] = []

    async def publish(self, event: BaseEvent) -> None:
        self.published.append(event)

    def status_events(self) -> list[InstagramStatusChangedEvent]:
        return [e for e in self.published if isinstance(e, InstagramStatusChangedEvent)]


def _make_service(db_session, graph_client=None, events=None) -> tuple[InstagramOAuthService, FakeEventPublisher]:
    events = events or FakeEventPublisher()
    service = InstagramOAuthService(
        settings=get_settings(),
        oauth_state_repo=OAuthStateRepository(db_session),
        instagram_account_repo=InstagramAccountRepository(db_session),
        graph_client=graph_client or FakeInstagramGraphClient(),
        event_publisher=events,
    )
    return service, events


async def test_connect_publishes_connected_true(db_session):
    service, events = _make_service(db_session)
    user_id = uuid.uuid4()

    authorization_url = await service.create_connect_request(user_id=user_id)
    state = authorization_url.split("state=")[1]
    account = await service.handle_callback(code="auth-code", state=state)

    status_events = events.status_events()
    assert len(status_events) == 1
    assert status_events[0].user_id == str(user_id)
    assert status_events[0].connected is True
    assert status_events[0].token_expired is False
    # Unified Notifications Phase 1: which account, and that this is a real connect (not a replay).
    assert status_events[0].instagram_account_id == str(account.id)
    assert status_events[0].reason == "oauth_connected"


async def test_disconnect_publishes_connected_false(db_session):
    service, events = _make_service(db_session)
    user_id = uuid.uuid4()
    authorization_url = await service.create_connect_request(user_id=user_id)
    state = authorization_url.split("state=")[1]
    account = await service.handle_callback(code="auth-code", state=state)
    events.published.clear()

    await service.disconnect(user_id=user_id, account_id=account.id)

    status_events = events.status_events()
    assert len(status_events) == 1
    assert status_events[0].connected is False
    assert status_events[0].reason == "user_disconnected"
    assert status_events[0].instagram_account_id == str(account.id)


async def test_connect_with_expired_token_publishes_token_expired_true(db_session):
    graph_client = FakeInstagramGraphClient()
    service, events = _make_service(db_session, graph_client)
    user_id = uuid.uuid4()
    authorization_url = await service.create_connect_request(user_id=user_id)
    state = authorization_url.split("state=")[1]

    account = await service.handle_callback(code="auth-code", state=state)
    # Simulate an already-expired token by mutating the persisted row directly
    # and re-triggering the publish path the same way a future token-refresh
    # worker would (out of scope for this milestone).
    account.token_expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
    await service._publish_instagram_status_changed(account, reason="oauth_connected")  # noqa: SLF001 - exercising the real method directly

    status_events = events.status_events()
    assert status_events[-1].token_expired is True
