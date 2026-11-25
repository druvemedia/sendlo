"""H1 / M2-B (2026-11-25): the automated review-reply publish re-checks the
owner's account restriction AFTER the AI generation, not only before it.

The reply-automation worker's per-item check (`owner_allows`) runs before the
generation, and a generation can take up to the AI chain timeout — longer than
the admin deletion's propagation wait. So `_automated_publish` (the final
pre-publish recheck) now reads the restriction gate fresh, before the
pre-write Google read, and once more immediately before the Google write.
RESTRICTED and UNKNOWN both refuse: zero Google writes, no new attempt, the
attempt's `workflow_status` unchanged and only `hold_reason` recording why.

Same harness as `test_gmb_reply_automation.py`: the real migrated schema via
the rollback `db_session`, `FakeGoogleBusinessProfileClient` for Google (no
network), a fake generator for the AI. The restriction gate is a recording
fake swapped in for `app.core.account_restriction.restriction_gate`, the
object both the worker's check and the service read at call time.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import func, select

import app.core.account_restriction as account_restriction
import app.db.session as db_session_module
from app.models.gmb_location import GmbLocation
from app.models.gmb_reply_generation_attempt import GmbReplyGenerationAttempt
from app.services.ai.input import GMBReplyGenerationResult
from sendlo_shared.account_restrictions import AccountRestricted, RestrictionState, RestrictionUnknown
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.test_gmb_reply_automation import (
    _DEFAULT_TEXT,
    _consented_location,
    _current,
    _make_service,
    _seed_review,
)

pytestmark = pytest.mark.asyncio

ALLOW, RESTRICTED, UNKNOWN = RestrictionState.ALLOW, RestrictionState.RESTRICTED, RestrictionState.UNKNOWN


class Gate:
    """The restriction gate: per-owner state (default ALLOW), recording every lookup. Same interface and semantics
    as `sendlo_shared.account_restrictions.AccountRestrictionGate`: `require_allowed` is derived from `state` exactly
    as the real one is (RESTRICTED -> `AccountRestricted`, UNKNOWN -> `RestrictionUnknown`), and `restricted_set` is
    `None` while any state is UNKNOWN (the real gate's "no trusted snapshot")."""

    def __init__(self):
        self.states: dict[uuid.UUID, RestrictionState] = {}
        self.lookups: list[uuid.UUID] = []

    async def state(self, user_id):
        user_id = uuid.UUID(str(user_id))
        self.lookups.append(user_id)
        return self.states.get(user_id, ALLOW)

    async def restricted_set(self):
        if any(s is UNKNOWN for s in self.states.values()):
            return None
        return {str(u) for u, s in self.states.items() if s is RESTRICTED}

    async def require_allowed(self, user_id) -> None:
        state = await self.state(user_id)
        if state is RESTRICTED:
            raise AccountRestricted(str(user_id))
        if state is UNKNOWN:
            raise RestrictionUnknown(str(user_id))


class _RestrictedMidGenerationGenerator:
    """The owner's account becomes `state` WHILE the (slow) AI call is in flight."""

    def __init__(self, gate: Gate, owner_id: uuid.UUID, state: RestrictionState):
        self.gate, self.owner_id, self.state, self.calls = gate, owner_id, state, 0

    async def generate(self, inputs):  # noqa: ARG002
        self.calls += 1
        self.gate.states[self.owner_id] = self.state
        return GMBReplyGenerationResult(
            text=_DEFAULT_TEXT, provider="fake", model="fake-1", prompt_tokens=1, completion_tokens=1
        )


class _RestrictedDuringGoogleReadClient(FakeGoogleBusinessProfileClient):
    """The owner's account becomes `state` during the pre-write Google read — the last moment before the write."""

    def __init__(self, gate: Gate, state: RestrictionState):
        super().__init__()
        self.gate, self.state, self.owner_id = gate, state, None

    async def get_review(self, *, access_token: str, review_resource: str) -> dict:
        result = await super().get_review(access_token=access_token, review_resource=review_resource)
        self.gate.states[self.owner_id] = self.state
        return result


@pytest.fixture
def gate(monkeypatch):
    fake = Gate()
    monkeypatch.setattr(account_restriction, "restriction_gate", fake)
    return fake


async def _worker_check_allows(db_session, monkeypatch, location_id) -> bool:
    """The reply-automation worker's own per-item check (`owner_allows`), on the test's session."""

    @asynccontextmanager
    async def scope():
        yield db_session

    monkeypatch.setattr(db_session_module.database, "session_scope", scope)
    return await account_restriction.owner_allows(GmbLocation, location_id, log_prefix="gmb_reply_automation")


async def _attempt_rows(db_session, review_id) -> int:
    return await db_session.scalar(
        select(func.count()).select_from(GmbReplyGenerationAttempt).where(GmbReplyGenerationAttempt.gmb_review_id == review_id)
    )


@pytest.mark.parametrize("state, hold_reason", [(RESTRICTED, "ACCOUNT_RESTRICTED"), (UNKNOWN, "RESTRICTION_UNKNOWN")])
async def test_owner_restricted_during_ai_generation_is_never_published(db_session, monkeypatch, gate, state, hold_reason):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    generator = _RestrictedMidGenerationGenerator(gate, owner_id, state)
    service = _make_service(db_session, client=client, generator=generator)

    assert await _worker_check_allows(db_session, monkeypatch, location.id) is True  # allowed when selected
    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert generator.calls == 1  # the AI ran (the owner was allowed when it started)
    assert result["status"] == "held" and result["hold_reason"] == hold_reason
    assert client.update_review_reply_calls == 0  # no Google write
    assert client.get_review_calls == 0  # refused before any Google call at all
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "APPROVED"  # unchanged: not PUBLISHED, not FAILED
    assert attempt.hold_reason == hold_reason
    assert attempt.published_text is None and attempt.publish_attempted_at is None
    assert await _attempt_rows(db_session, review.id) == 1  # no further attempt consumed
    assert gate.lookups.count(owner_id) >= 2  # the worker's check AND the final recheck both read the gate


@pytest.mark.parametrize("state, hold_reason", [(RESTRICTED, "ACCOUNT_RESTRICTED"), (UNKNOWN, "RESTRICTION_UNKNOWN")])
async def test_owner_restricted_during_the_pre_write_google_read_is_never_written(db_session, gate, state, hold_reason):
    owner_id = uuid.uuid4()
    client = _RestrictedDuringGoogleReadClient(gate, state)
    client.owner_id = owner_id
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    service = _make_service(db_session, client=client)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert client.get_review_calls == 1  # the reconciliation read happened while still allowed
    assert client.update_review_reply_calls == 0  # ...but the write was refused immediately before it
    assert result["status"] == "held" and result["hold_reason"] == hold_reason
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "APPROVED" and attempt.hold_reason == hold_reason
    assert attempt.published_text is None
    assert await _attempt_rows(db_session, review.id) == 1


async def test_an_active_owner_is_still_published_normally(db_session, monkeypatch, gate):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    service = _make_service(db_session, client=client)

    assert await _worker_check_allows(db_session, monkeypatch, location.id) is True
    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["reply"]["workflow_status"] == "PUBLISHED"
    assert client.update_review_reply_calls == 1
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "PUBLISHED" and attempt.hold_reason is None
    assert owner_id in gate.lookups  # the final recheck ran and allowed it


async def test_a_restricted_owner_of_another_account_does_not_block_this_one(db_session, gate):
    owner_id, someone_else = uuid.uuid4(), uuid.uuid4()
    gate.states[someone_else] = RESTRICTED
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)

    result = await _make_service(db_session, client=client).automate_review(review_id=review.id, location_id=location.id)

    assert result["reply"]["workflow_status"] == "PUBLISHED" and client.update_review_reply_calls == 1


# ------------------------------------------------------------------------------------------------------------------
# The same final recheck, without a database: `_automated_publish` itself, with its collaborators replaced by
# in-memory fakes (its Google read and Google write are recorded, never made). Pins exactly WHERE the two
# restriction reads sit — after every earlier recheck, before the Google read, and between that read and the write.
# ------------------------------------------------------------------------------------------------------------------
class _Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _unit_service(gate: Gate, owner_id, *, flip_during_read: RestrictionState | None = None):
    from types import SimpleNamespace

    from app.models.enums import GmbReplyApprovedBy, GmbReplyMode, GmbReplyWorkflowStatus
    from app.services.gmb_reply_generation_service import GmbReplyGenerationService

    calls: list[str] = []
    snapshot = object()
    current = _Obj(
        id=uuid.uuid4(), gmb_review_id=uuid.uuid4(), attempt=1, approved_text=_DEFAULT_TEXT, hold_reason=None,
        workflow_status=GmbReplyWorkflowStatus.APPROVED.value, approved_by=GmbReplyApprovedBy.AUTOMATION_RULE.value,
        review_revision_snapshot=snapshot, publish_attempted_at=None,
    )
    review = _Obj(id=current.gmb_review_id, star_rating=5, google_update_time=snapshot,
                  google_review_resource="locations/1/reviews/1")
    location = _Obj(id=uuid.uuid4(), gmb_account_id=uuid.uuid4(), google_location_resource="locations/1")
    account = _Obj(id=location.gmb_account_id, user_id=owner_id, connected=True)

    async def returns(value):
        return value

    svc = object.__new__(GmbReplyGenerationService)  # no constructor: only what `_automated_publish` touches
    svc._consents = SimpleNamespace(get_active=lambda *a, **k: returns(object()))
    svc._automation = SimpleNamespace(get_or_create_default=lambda *a, **k: returns(
        _Obj(reply_mode=GmbReplyMode.AUTO_4_5.value)))
    svc._accounts = SimpleNamespace(get_by_id=lambda *a, **k: returns(account))
    svc._reviews = SimpleNamespace(get_by_id=lambda *a, **k: returns(review))
    svc._attempts = SimpleNamespace(get_current=lambda *a, **k: returns(current), save=lambda row: returns(row))
    svc._db = SimpleNamespace(commit=lambda: returns(None))
    svc._outcome = lambda row: {"reply": {"workflow_status": row.workflow_status}}

    async def google_read(acct, resource):
        calls.append("google_read")
        if flip_during_read is not None:
            gate.states[owner_id] = flip_during_read
        return {}

    async def google_write(**kw):
        calls.append("google_write")
        return {"reply": {"workflow_status": "PUBLISHED"}}

    svc._fetch_google_review_with_retry = google_read
    svc._reconcile_from_review_get = lambda review, state: returns({})
    svc._resolve_existing_reply = lambda *a, **k: returns(None)
    svc._write_approved_reply = google_write
    return svc, review, location, current, calls


@pytest.mark.parametrize("state, hold_reason", [(RESTRICTED, "ACCOUNT_RESTRICTED"), (UNKNOWN, "RESTRICTION_UNKNOWN")])
async def test_unit_a_restricted_or_unknown_owner_gets_no_google_call_at_all(gate, state, hold_reason):
    owner_id = uuid.uuid4()
    gate.states[owner_id] = state  # became restricted while the AI generated (generation is before this method)
    svc, review, location, current, calls = _unit_service(gate, owner_id)

    result = await svc._automated_publish(review=review, location=location, current=current)

    assert calls == []  # neither the Google read nor the Google write
    assert result["status"] == "held" and result["hold_reason"] == hold_reason
    assert current.hold_reason == hold_reason and current.workflow_status == "APPROVED"
    assert current.publish_attempted_at is None


@pytest.mark.parametrize("state, hold_reason", [(RESTRICTED, "ACCOUNT_RESTRICTED"), (UNKNOWN, "RESTRICTION_UNKNOWN")])
async def test_unit_a_restriction_landing_during_the_google_read_stops_the_write(gate, state, hold_reason):
    owner_id = uuid.uuid4()
    svc, review, location, current, calls = _unit_service(gate, owner_id, flip_during_read=state)

    result = await svc._automated_publish(review=review, location=location, current=current)

    assert calls == ["google_read"]  # the read happened while allowed; the write was refused right before it
    assert result["hold_reason"] == hold_reason and current.workflow_status == "APPROVED"


async def test_unit_an_allowed_owner_is_written(gate):
    owner_id = uuid.uuid4()
    svc, review, location, current, calls = _unit_service(gate, owner_id)

    result = await svc._automated_publish(review=review, location=location, current=current)

    assert calls == ["google_read", "google_write"]
    assert result == {"reply": {"workflow_status": "PUBLISHED"}} and current.hold_reason is None
    assert gate.lookups == [owner_id, owner_id]  # two fresh restriction reads, both for this owner
