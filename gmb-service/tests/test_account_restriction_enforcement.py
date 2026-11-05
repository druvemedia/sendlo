"""Sendlo V1.1 §5.7 — gmb-service never publishes to Google (scheduled
posts, automatic review replies) for an owner with an open account-deletion
request, and publishes nothing when restriction state is UNKNOWN. Restricted
rows are excluded IN the selection query (they never occupy batch slots) and
are left untouched, so a cancelled request resumes normally. Real Postgres +
the worker's real service graph; Google faked; the gate stubbed (it is
integration-tested in review-service)."""

from __future__ import annotations

import pytest

from app.db.session import database
from app.models.gmb_account import GmbAccount
from app.workers import post_schedule_worker, reply_automation_worker
from sendlo_shared.account_restrictions import RestrictionState
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.image_test_utils import make_store
from tests.schedule_test_utils import schedule_settings
from tests.test_gmb_post_schedule_worker import _run, _seed, _status, created  # noqa: F401
from tests.test_reply_automation_worker import (  # noqa: F401
    _cleanup,
    _create_consented_location,
    _dispose_shared_engine_between_tests,
    fake_google,
)

pytestmark = pytest.mark.asyncio


class StubGate:
    def __init__(self, restricted: set[str] | None):
        self._restricted = restricted

    async def restricted_set(self):
        return self._restricted

    async def state(self, user_id):
        if self._restricted is None:
            return RestrictionState.UNKNOWN
        return RestrictionState.RESTRICTED if str(user_id) in self._restricted else RestrictionState.ALLOW


async def test_scheduled_post_of_a_restricted_owner_is_not_published_and_stays_due(created, monkeypatch):
    store, _ = make_store(schedule_settings())
    client = FakeGoogleBusinessProfileClient()
    restricted, restricted_id = await _seed(created, store, minutes_ago=1)
    free, free_id = await _seed(created, store, minutes_ago=1)
    monkeypatch.setattr(post_schedule_worker, "restriction_gate", StubGate({str(restricted.owner_id)}))

    assert await _run(schedule_settings(), client, store) == 1  # only the unrestricted owner's post

    assert (await _status(restricted_id)).status == "SCHEDULED"  # untouched: resumes if the request is cancelled
    assert (await _status(free_id)).status == "PUBLISHED"
    assert client.create_local_post_calls == 1 and client.create_local_post_call_log[0][0] == free.location_resource


async def test_unknown_restriction_state_publishes_no_post(created, monkeypatch):
    store, _ = make_store(schedule_settings())
    client = FakeGoogleBusinessProfileClient()
    _, sid = await _seed(created, store, minutes_ago=1)
    monkeypatch.setattr(post_schedule_worker, "restriction_gate", StubGate(None))

    assert await _run(schedule_settings(), client, store) == 0
    assert (await _status(sid)).status == "SCHEDULED" and client.create_local_post_calls == 0


@pytest.mark.parametrize("restricted_owner", [True, False])
async def test_automatic_review_reply_respects_the_restriction(fake_google, monkeypatch, restricted_owner):
    from app.core.config import get_settings

    location_id, account_id, _, _ = await _create_consented_location()
    try:
        async with database.session_scope() as session:
            owner = str((await session.get(GmbAccount, account_id)).user_id)
        monkeypatch.setattr(
            reply_automation_worker, "restriction_gate", StubGate({owner} if restricted_owner else set())
        )
        processed = await reply_automation_worker.run_once(settings=get_settings())
        assert processed == (0 if restricted_owner else 1)
        assert fake_google.update_review_reply_calls == (0 if restricted_owner else 1)
    finally:
        await _cleanup(location_id, account_id)


async def test_unknown_restriction_state_replies_to_nothing(fake_google, monkeypatch):
    from app.core.config import get_settings

    location_id, account_id, _, _ = await _create_consented_location()
    try:
        monkeypatch.setattr(reply_automation_worker, "restriction_gate", StubGate(None))
        assert await reply_automation_worker.run_once(settings=get_settings()) == 0
        assert fake_google.update_review_reply_calls == 0
    finally:
        await _cleanup(location_id, account_id)
