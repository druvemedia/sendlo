"""Sendlo V1.1 §5.7 — account-restriction enforcement in instagram-service.

`MetaCallGuard.ensure_can_call` is the single choke point for every Meta
call made on a user's behalf (legacy DMs, workflow SEND_DM / send-message,
public replies, hide-comment). These tests drive the real DM delivery path
with a stubbed gate (the gate itself is integration-tested in
review-service) and assert that a restricted owner's DM is given up with no
Meta call, and that an unknown state defers instead of sending."""

import uuid
from datetime import datetime, timezone

import pytest

from app.models.enums import DeliveryStatus
from app.services import meta_call_guard
from sendlo_shared.account_restrictions import RestrictionState
from tests.fake_graph_client import FakeInstagramGraphClient
from tests.test_delivery_manager import (  # noqa: F401 — fixture re-export
    StubRateLimiter,
    _disable_watermark,
    _make_account,
    _make_delivery,
    _manager,
    redis_client,
)

pytestmark = pytest.mark.asyncio


class StubGate:
    def __init__(self, states: dict[str, RestrictionState], default=RestrictionState.ALLOW):
        self.states, self.default, self.asked = states, default, []

    async def state(self, user_id):
        self.asked.append(str(user_id))
        return self.states.get(str(user_id), self.default)


async def _attempt(db_session, redis_client, monkeypatch, gate):
    account = await _make_account(db_session)
    await _disable_watermark(redis_client, account.user_id)
    delivery = await _make_delivery(db_session, instagram_account_id=account.id, user_id=account.user_id,
                                    comment_created_at=datetime.now(timezone.utc))
    graph = FakeInstagramGraphClient()
    monkeypatch.setattr(meta_call_guard, "restriction_gate", gate(account.user_id))
    manager = _manager(db_session, graph_client=graph, rate_limiter=StubRateLimiter(), redis_client=redis_client)
    await manager.attempt_delivery(delivery)
    return delivery, graph


async def test_restricted_owner_dm_is_given_up_without_any_meta_call(db_session, redis_client, monkeypatch):
    delivery, graph = await _attempt(
        db_session, redis_client, monkeypatch, lambda uid: StubGate({str(uid): RestrictionState.RESTRICTED})
    )
    assert delivery.status == DeliveryStatus.FAILED and graph.sent_dms == []
    assert "account-deletion" in (delivery.last_error or "")


async def test_unknown_restriction_state_defers_and_never_sends(db_session, redis_client, monkeypatch):
    delivery, graph = await _attempt(
        db_session, redis_client, monkeypatch, lambda uid: StubGate({}, default=RestrictionState.UNKNOWN)
    )
    assert delivery.status == DeliveryStatus.PENDING and delivery.next_retry_at is not None
    assert graph.sent_dms == []


async def test_unrestricted_owner_still_sends(db_session, redis_client, monkeypatch):
    delivery, graph = await _attempt(
        db_session, redis_client, monkeypatch, lambda uid: StubGate({str(uuid.uuid4()): RestrictionState.RESTRICTED})
    )
    assert delivery.status == DeliveryStatus.SENT and len(graph.sent_dms) == 1


async def test_disabled_enforcement_is_the_default_and_changes_nothing():
    from app.core.account_restriction import restriction_gate

    assert restriction_gate.enabled is False
    assert await restriction_gate.state(uuid.uuid4()) is RestrictionState.ALLOW
