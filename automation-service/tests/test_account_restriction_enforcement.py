"""Sendlo V1.1 §5.7 — automation-service never matches (no event, no
cooldown, no quota) for an owner with an open account-deletion request.
UNKNOWN is passed on: the side effect itself is gated fail-closed in
instagram-service's MetaCallGuard."""

import uuid

import pytest

from app.models.enums import MatchType
from app.services import automation_service
from app.services.exceptions import AutomationDisabled
from sendlo_shared.account_restrictions import RestrictionState
from tests.test_automation_service import _comment_event, _make_service, redis_client  # noqa: F401

pytestmark = pytest.mark.asyncio


class StubGate:
    def __init__(self, state):
        self._state = state

    async def state(self, user_id):
        return self._state


async def _setup(db_session, redis_client, monkeypatch, state):
    service, publisher = _make_service(db_session, redis_client)
    account_id = uuid.uuid4()
    await service.create_automation(
        user_id=uuid.uuid4(), instagram_account_id=account_id, keyword="guide", match_type=MatchType.CONTAINS,
        message_template="Hi", link=None,
    )
    monkeypatch.setattr(automation_service, "restriction_gate", StubGate(state))
    return service, publisher, _comment_event(account_id, text="send me the guide")


async def test_restricted_owner_never_matches(db_session, redis_client, monkeypatch):
    service, publisher, event = await _setup(db_session, redis_client, monkeypatch, RestrictionState.RESTRICTED)
    with pytest.raises(AutomationDisabled):
        await service.process_comment_event(event)
    assert publisher.published == []


@pytest.mark.parametrize("state", [RestrictionState.ALLOW, RestrictionState.UNKNOWN])
async def test_allowed_or_unknown_still_matches_and_defers_enforcement_downstream(
    db_session, redis_client, monkeypatch, state
):
    service, publisher, event = await _setup(db_session, redis_client, monkeypatch, state)
    assert await service.process_comment_event(event) is not None
    assert len(publisher.published) == 1
