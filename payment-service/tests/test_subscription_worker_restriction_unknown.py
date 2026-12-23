"""H1 release-candidate fix (2026-11-25): an UNKNOWN account-restriction state
on one stuck subscription must not abort the subscription worker's pass.

Reconciling a stuck PENDING AUTO subscription that Razorpay reports `active`
goes through `SubscriptionService.mark_activated`, which (H1) asks the
restriction gate about the owner and raises `RestrictionUnknown` when no
trusted snapshot exists. Before this fix that exception escaped the row's
`except ExternalServiceException`, aborted `run_once`, and — every pass —
starved the period-end cancellation, MANUAL grace and plan-change sweeps.

These tests drive the REAL `run_once` and the REAL `SubscriptionService`
(`mark_activated` and its restriction/refusal path) over in-memory fakes:
repositories, Razorpay, the event publisher and the restriction gate. Nothing
touches a database, a broker or the network. The later sweeps' own behaviour
is covered by `test_subscription_worker.py`; here they are spied on, to prove
they are REACHED in the same pass.
"""

from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import get_settings
from app.models.enums import BillingInterval, RenewalMode, SubscriptionStatus
from app.models.plan import Plan
from app.models.subscription import Subscription
from app.services.subscription_service import SubscriptionService
from app.workers import subscription_worker
from sendlo_shared.account_restrictions import RestrictionState
from sendlo_shared.event_bus import SubscriptionActivatedEvent
from sendlo_shared.exceptions import ExternalServiceException

pytestmark = pytest.mark.asyncio

ALLOW, RESTRICTED, UNKNOWN = RestrictionState.ALLOW, RestrictionState.RESTRICTED, RestrictionState.UNKNOWN


# ----------------------------------------------------------------------------------------------- fakes
class Gate:
    """The restriction gate: per-owner state for `state()`, and what `restricted_set()` answers (None = unknown)."""

    def __init__(self, *, states: dict[uuid.UUID, RestrictionState] | None = None, restricted_set=frozenset()):
        self.states = states or {}
        self.restricted = restricted_set

    async def state(self, user_id):
        return self.states.get(uuid.UUID(str(user_id)), ALLOW)

    async def restricted_set(self):
        return None if self.restricted is None else set(self.restricted)


class Razorpay:
    """Answers `fetch_subscription` from `statuses` (an Exception there is raised); records every call."""

    def __init__(self, statuses: dict[str, object] | None = None) -> None:
        self.statuses = statuses or {}
        self.calls: list[tuple[str, str]] = []

    async def fetch_subscription(self, *, provider_subscription_id: str) -> dict:
        self.calls.append(("fetch_subscription", provider_subscription_id))
        answer = self.statuses.get(provider_subscription_id, "active")
        if isinstance(answer, Exception):
            raise answer
        return {"status": answer}

    async def cancel_subscription(self, *, provider_subscription_id: str, cancel_at_cycle_end: bool) -> dict:
        self.calls.append(("cancel_subscription", provider_subscription_id))
        self.statuses[provider_subscription_id] = "cancelled"
        return {"status": "cancelled"}

    def calls_for(self, provider_subscription_id: str) -> list[str]:
        return [name for name, pid in self.calls if pid == provider_subscription_id]


class Subscriptions:
    """The repository surface `run_once` and `SubscriptionService.mark_activated` use."""

    def __init__(self) -> None:
        self.rows: dict[uuid.UUID, Subscription] = {}
        self.stuck: list[Subscription] = []
        self.pending_cancellation: list[Subscription] = []
        self.manual_grace_expired: list[Subscription] = []
        self.plan_change_due: list[Subscription] = []

    def add(self, sub: Subscription) -> Subscription:
        self.rows[sub.id] = sub
        return sub

    async def list_stuck_for_reconciliation(self, *, older_than):
        return list(self.stuck)

    async def list_pending_cancellation_due(self, *, now):
        return list(self.pending_cancellation)

    async def list_manual_pending_abandoned(self, *, older_than):
        return []

    async def list_manual_active_period_ended(self, *, now):
        return []

    async def list_manual_grace_expired(self, *, now):
        return list(self.manual_grace_expired)

    async def list_auto_plan_change_due(self, *, now):
        return list(self.plan_change_due)

    async def get_by_provider_subscription_id(self, provider_subscription_id: str):
        return next((s for s in self.rows.values() if s.provider_subscription_id == provider_subscription_id), None)

    async def get_by_id(self, subscription_id):
        return self.rows.get(subscription_id)

    async def save(self, sub: Subscription) -> None:
        self.rows[sub.id] = sub


class Plans:
    def __init__(self, plan: Plan) -> None:
        self.plan = plan

    async def get_by_id(self, plan_id):
        return self.plan


class Audit:
    def __init__(self) -> None:
        self.records: list[dict] = []

    async def record(self, **kwargs) -> None:
        self.records.append(kwargs)

    def actions_for(self, sub: Subscription) -> list[str]:
        return [r["action"] for r in self.records if r.get("entity_id") == sub.id]


class Publisher:
    def __init__(self) -> None:
        self.events: list = []

    async def publish(self, event) -> None:
        self.events.append(event)


class World:
    """One worker environment: fakes wired into `subscription_worker` and a REAL `SubscriptionService`."""

    def __init__(self, monkeypatch, gate: Gate, razorpay: Razorpay) -> None:
        self.plan = Plan(id=uuid.uuid4(), slug="h1-pro", name="Pro", amount=199900, currency="INR",
                         billing_interval=BillingInterval.MONTHLY, trial_days=0, features={}, limits={})
        self.subs, self.audit, self.publisher, self.gate, self.razorpay = Subscriptions(), Audit(), Publisher(), gate, razorpay
        self.service = SubscriptionService(
            plan_repo=Plans(self.plan), subscription_repo=self.subs, audit_log_repo=self.audit, razorpay=razorpay,
            event_publisher=self.publisher, settings=get_settings(), restriction_gate=gate)
        self.swept: dict[str, list[uuid.UUID]] = {"period_end": [], "grace_expiry": [], "plan_change": []}

        async def period_end(*, subscription):
            self.swept["period_end"].append(subscription.id)
            return []

        async def grace_expiry(subscription):
            self.swept["grace_expiry"].append(subscription.id)
            return []

        async def plan_change(subscription):
            self.swept["plan_change"].append(subscription.id)
            return []

        self.service.enforce_period_end_cancellation = period_end
        self.service.mark_manual_expired_after_grace = grace_expiry
        self.service.apply_auto_plan_change = plan_change

        class _Session:
            async def commit(self) -> None:
                """The worker commits after each plan change; these fakes store nothing."""

        @asynccontextmanager
        async def session_scope():
            yield _Session()

        class _Database:
            pass

        database = _Database()
        database.session_scope = session_scope
        monkeypatch.setattr(subscription_worker, "database", database)
        monkeypatch.setattr(subscription_worker, "SubscriptionRepository", lambda session: self.subs)
        monkeypatch.setattr(subscription_worker, "_build_subscription_service", lambda session, *, razorpay: self.service)
        monkeypatch.setattr(subscription_worker, "event_publisher", self.publisher)
        monkeypatch.setattr(subscription_worker.account_restriction, "restriction_gate", gate)

    def sub(self, *, status=SubscriptionStatus.PENDING, mode=RenewalMode.AUTO, **fields) -> Subscription:
        return self.subs.add(Subscription(
            id=uuid.uuid4(), user_id=uuid.uuid4(), plan_id=self.plan.id, status=status, renewal_mode=mode,
            provider_subscription_id=f"sub_h1w_{uuid.uuid4().hex[:10]}" if mode == RenewalMode.AUTO else None,
            cancel_at_period_end=False, **fields))

    async def run(self) -> int:
        return await subscription_worker.run_once(settings=get_settings(), razorpay=self.razorpay)


def _other_sweeps(world: World):
    """One row due in each later sweep: period-end cancellation, MANUAL grace expiry, plan change."""
    period_end = world.sub(status=SubscriptionStatus.ACTIVE)
    period_end.cancel_at_period_end = True
    grace = world.sub(status=SubscriptionStatus.PAST_DUE, mode=RenewalMode.MANUAL,
                      grace_until=datetime.now(timezone.utc) - timedelta(hours=1))
    plan_change = world.sub(status=SubscriptionStatus.ACTIVE)
    world.subs.pending_cancellation = [period_end]
    world.subs.manual_grace_expired = [grace]
    world.subs.plan_change_due = [plan_change]
    return period_end, grace, plan_change


def _logged(caplog, message: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == message]


# ----------------------------------------------------------------------------------------------- tests
async def test_an_unknown_row_is_not_activated_and_the_rest_of_the_pass_still_runs(monkeypatch, caplog):
    """One owner's state is unknown (e.g. no trusted snapshot for that lookup) while the gate can still answer the
    plan-change sweep: the unknown row is skipped untouched, a LATER stuck row and every later sweep still run."""
    gate = Gate(restricted_set=frozenset())
    world = World(monkeypatch, gate, Razorpay())
    unknown, later = world.sub(), world.sub()
    gate.states = {unknown.user_id: UNKNOWN, later.user_id: ALLOW}
    world.subs.stuck = [unknown, later]
    period_end, grace, plan_change = _other_sweeps(world)

    with caplog.at_level(logging.WARNING):
        touched = await world.run()

    assert unknown.status == SubscriptionStatus.PENDING  # not activated, not cancelled, not expired
    assert world.audit.actions_for(unknown) == [] and world.razorpay.calls_for(unknown.provider_subscription_id) == [
        "fetch_subscription"]  # read only: no cancel, no other provider call
    assert later.status == SubscriptionStatus.ACTIVE  # the row after it was still reconciled
    assert any(isinstance(e, SubscriptionActivatedEvent) and e.subscription_id == str(later.id)
               for e in world.publisher.events)
    assert world.swept == {"period_end": [period_end.id], "grace_expiry": [grace.id], "plan_change": [plan_change.id]}
    assert touched == 4  # the reconciled row + the three later sweeps; the skipped row is not counted
    (warning,) = _logged(caplog, "subscription_worker.reconcile_deferred_restriction_unknown")
    assert warning.subscription_id == str(unknown.id)
    assert str(unknown.user_id) not in warning.getMessage()  # the exception text (it carries the user id) isn't logged


async def test_a_platform_wide_unknown_state_still_reaches_every_later_sweep(monkeypatch, caplog):
    """auth-service unreachable for every lookup: reconciliation and plan changes defer (fail closed), but the
    period-end cancellation and MANUAL grace-expiry sweeps — which need no restriction answer — still run."""
    gate = Gate(restricted_set=None)
    world = World(monkeypatch, gate, Razorpay())
    stuck = world.sub()
    gate.states = {stuck.user_id: UNKNOWN}
    world.subs.stuck = [stuck]
    period_end, grace, plan_change = _other_sweeps(world)

    with caplog.at_level(logging.WARNING):
        await world.run()

    assert stuck.status == SubscriptionStatus.PENDING
    assert world.swept["period_end"] == [period_end.id] and world.swept["grace_expiry"] == [grace.id]
    assert world.swept["plan_change"] == []  # reached, and deferred by its own fail-closed rule
    assert _logged(caplog, "subscription_worker.plan_change_deferred_restriction_unknown")


@pytest.mark.parametrize("later_state, expected_status, provider_calls", [
    (ALLOW, SubscriptionStatus.ACTIVE, ["fetch_subscription"]),
    (RESTRICTED, SubscriptionStatus.CANCELLED, ["fetch_subscription", "fetch_subscription", "cancel_subscription"]),
])
async def test_a_skipped_row_is_reconciled_normally_once_restriction_state_is_known(
    monkeypatch, later_state, expected_status, provider_calls
):
    """Pass 1: state unknown -> skipped. Pass 2: the existing H1 behaviour — an allowed owner is activated; a
    restricted owner's mandate is cancelled at Razorpay (verified) and the row ends CANCELLED, never ACTIVE."""
    gate = Gate()
    world = World(monkeypatch, gate, Razorpay())
    sub = world.sub()
    world.subs.stuck = [sub]

    gate.states = {sub.user_id: UNKNOWN}
    await world.run()
    assert sub.status == SubscriptionStatus.PENDING

    gate.states = {sub.user_id: later_state}
    world.razorpay.calls.clear()
    await world.run()

    assert sub.status == expected_status
    assert world.razorpay.calls_for(sub.provider_subscription_id) == provider_calls
    if later_state is RESTRICTED:
        assert "subscription.activation_refused_account_restricted" in world.audit.actions_for(sub)


async def test_external_service_errors_keep_their_existing_handling(monkeypatch, caplog):
    gate = Gate()
    razorpay = Razorpay()
    world = World(monkeypatch, gate, razorpay)
    failing, later = world.sub(), world.sub()
    razorpay.statuses[failing.provider_subscription_id] = ExternalServiceException("Razorpay doesn't know this id")
    world.subs.stuck = [failing, later]
    period_end, grace, plan_change = _other_sweeps(world)

    with caplog.at_level(logging.WARNING):
        await world.run()

    assert failing.status == SubscriptionStatus.PENDING and later.status == SubscriptionStatus.ACTIVE
    assert world.swept == {"period_end": [period_end.id], "grace_expiry": [grace.id], "plan_change": [plan_change.id]}
    (warning,) = _logged(caplog, "subscription_worker.reconcile_failed")
    assert warning.subscription_id == str(failing.id)
    assert not _logged(caplog, "subscription_worker.reconcile_deferred_restriction_unknown")


async def test_unexpected_errors_are_not_swallowed(monkeypatch):
    """Only `ExternalServiceException` and `RestrictionUnknown` are handled per row; a programming error still
    surfaces (and, as before this fix, ends the pass — `run_forever` logs it)."""
    world = World(monkeypatch, Gate(), Razorpay())
    sub = world.sub()
    world.subs.stuck = [sub]
    _other_sweeps(world)

    async def broken(**kwargs):
        raise RuntimeError("a bug, not a provider or restriction failure")

    world.service.mark_activated = broken

    with pytest.raises(RuntimeError, match="a bug"):
        await world.run()
    assert world.swept == {"period_end": [], "grace_expiry": [], "plan_change": []}
