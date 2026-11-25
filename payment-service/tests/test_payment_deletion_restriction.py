"""H1 (2026-11-25): a restricted account — locked by a manual admin hard delete,
deleted and kept in the snapshot by auth-service's tombstone, or with an open
self-service deletion request — can't start a new Razorpay order, mandate,
payment, renewal or plan change, and no webhook can activate a subscription for
it.

The gap this closes: a still-valid access token issued before a hard delete's
lock could call `POST /checkout/order` after the deletion's
`payment-service:subscription-cancel` step, authorise a new AUTO mandate, and
the webhook would activate it for an identity that was then deleted — charging
someone who can no longer log in to cancel.

Routes: the REAL gate (enabled, `refresh_after_seconds=0`, in-memory snapshot
fetcher in auth-service's role) and a `respx` router that matches EVERY host,
so any Razorpay call is recorded (and none can leave the process).
Webhooks: `SubscriptionService` with a recording fake Razorpay provider, plus
the full `payment_outbox_worker` path.
"""

from __future__ import annotations

import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
import redis as sync_redis
import respx
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

import app.core.account_restriction as account_restriction
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.account_restriction_snapshot import account_restriction_snapshot
from app.models.audit_log import AuditLog
from app.models.enums import BillingInterval, ProcessingStatus, RenewalMode, SubscriptionStatus
from app.models.payment import Payment
from app.models.plan import Plan
from app.models.subscription import Subscription
from app.models.webhook_event import WebhookEvent
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.repositories.webhook_event_repository import WebhookEventRepository
from app.services.subscription_service import SubscriptionService
from app.workers import payment_outbox_worker, subscription_worker
from sendlo_shared.account_restrictions import AccountRestrictionGate, RestrictionUnknown
from sendlo_shared.event_bus import SubscriptionActivatedEvent, SubscriptionCancelledEvent
from sendlo_shared.security import create_access_token
from tests.fake_event_publisher import FakeEventPublisher

#: Every user route that can start an order, a mandate, a payment, a renewal or a plan change.
GATED = [
    ("POST", "/api/v1/checkout/order"),
    ("POST", "/api/v1/checkout/verify"),
    ("POST", "/api/v1/payments/{payment_id}/retry"),
    ("POST", "/api/v1/subscription/resume"),
    ("POST", "/api/v1/subscription/manual-renew"),
    ("POST", "/api/v1/subscription/change-plan"),
]
#: Non-GET user routes left open, and why.
OPEN_WRITES = {
    ("POST", "/api/v1/subscription/cancel"): "cleanup: stops a subscription",
}
HOW_RESTRICTED = ["locked-by-hard-delete", "deleted-tombstoned", "self-service-request-open"]


# ----------------------------------------------------------------------------------------------- the gate
class Snapshot:
    """auth-service's role: the restricted set (None = unreachable -> UNKNOWN)."""

    def __init__(self) -> None:
        self.restricted: set[str] | None = set()

    async def fetch(self) -> dict:
        if self.restricted is None:
            raise ConnectionError("auth-service unreachable")
        return {"user_ids": sorted(self.restricted), "server_time": datetime.now(timezone.utc).isoformat()}


@asynccontextmanager
async def _no_table():
    raise RuntimeError("snapshot table deliberately unavailable in this test")
    yield  # pragma: no cover


def _gate(snapshot: Snapshot) -> AccountRestrictionGate:
    return AccountRestrictionGate(table=account_restriction_snapshot, session_factory=_no_table,
                                  fetch_snapshot=snapshot.fetch, enabled=True,
                                  refresh_after_seconds=0.0, max_staleness_seconds=0.0)


@pytest.fixture
def snapshot(monkeypatch) -> Snapshot:
    snap = Snapshot()
    monkeypatch.setattr(account_restriction, "restriction_gate", _gate(snap))
    return snap


class FakeRazorpay:
    """Records every provider call; any method answers like a healthy Razorpay. `status` = what a fetch reports."""

    def __init__(self, status: str = "authenticated") -> None:
        self.status = status
        self.calls: list[tuple[str, dict]] = []

    def __getattr__(self, name):
        async def call(**kwargs):
            self.calls.append((name, kwargs))
            if name == "fetch_subscription":
                return {"status": self.status}
            if name == "cancel_subscription":
                self.status = "cancelled"
                return {"status": "cancelled"}
            return {"id": f"{name}_{uuid.uuid4().hex[:8]}", "status": "active"}

        return call

    def calls_for(self, provider_subscription_id: str) -> list[str]:
        return [name for name, kw in self.calls if kw.get("provider_subscription_id") == provider_subscription_id]

    async def close(self) -> None:
        return None


# ----------------------------------------------------------------------------------------------- routes
def _token(user_id: uuid.UUID) -> dict[str, str]:
    s = get_settings()
    token = create_access_token(subject=str(user_id), secret_key=s.jwt_secret_key, algorithm=s.jwt_algorithm,
                                session_id=str(uuid.uuid4()), issuer=s.jwt_issuer, audience=s.jwt_audience)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def api(snapshot):
    sync_redis.Redis.from_url(get_settings().redis_url, decode_responses=True).delete("ratelimit:checkout:testclient")
    answers: dict[tuple[str, str], httpx.Response] = {}  # (method, path suffix) -> answer; anything else: 500

    def answer(request: httpx.Request) -> httpx.Response:
        for (method, suffix), response in answers.items():
            if request.method == method and request.url.path.endswith(suffix):
                return response
        return httpx.Response(500, json={"error": "unexpected provider call"})

    with respx.mock(assert_all_called=False, assert_all_mocked=True) as provider:
        everything = provider.route().mock(side_effect=answer)  # every host, every path: nothing leaves the process
        with TestClient(app) as client:
            yield client, snapshot, answers, everything


def _call(client, method: str, path: str, user_id: uuid.UUID, body: dict | None = None):
    concrete = re.sub(r"\{[^}]+\}", lambda _: str(uuid.uuid4()), path)
    return client.request(method, concrete, headers=_token(user_id), json=body if body is not None else {})


def _code(response) -> str | None:
    errors = response.json().get("errors") or []
    return errors[0].get("code") if errors else None


def test_every_user_write_route_is_classified():
    writes = {(m.upper(), p) for p, ops in app.openapi()["paths"].items() for m in ops
              if m.upper() != "GET" and "/internal" not in p and not p.startswith("/api/v1/webhook")}
    assert writes == set(GATED) | set(OPEN_WRITES), {
        "unclassified": sorted(writes - set(GATED) - set(OPEN_WRITES)),
        "listed_but_not_served": sorted((set(GATED) | set(OPEN_WRITES)) - writes),
    }


@pytest.mark.parametrize("how", HOW_RESTRICTED)
@pytest.mark.parametrize("method, path", GATED)
def test_a_restricted_account_is_refused_before_any_razorpay_call(api, method, path, how):
    client, snap, _, everything = api
    user_id = uuid.uuid4()
    snap.restricted = {str(user_id)}

    response = _call(client, method, path, user_id, {"plan_id": str(uuid.uuid4())})

    assert response.status_code == 403 and _code(response) == "ACCOUNT_RESTRICTED", (path, response.text)
    assert everything.call_count == 0  # no request reached the (mocked) provider


@pytest.mark.parametrize("method, path", GATED)
def test_unknown_restriction_state_fails_closed(api, method, path):
    client, snap, _, everything = api
    snap.restricted = None
    response = _call(client, method, path, uuid.uuid4(), {"plan_id": str(uuid.uuid4())})
    assert response.status_code == 503 and _code(response) == "TEMPORARILY_UNAVAILABLE", (path, response.text)
    assert everything.call_count == 0


@pytest.mark.asyncio
async def test_a_refused_checkout_writes_no_billing_row(api):
    client, snap, _, everything = api
    user_id = uuid.uuid4()
    plan = await _committed_plan(BillingInterval.ONE_TIME)
    snap.restricted = {str(user_id)}

    assert client.post("/api/v1/checkout/order", json={"plan_id": str(plan.id)}, headers=_token(user_id)).status_code == 403

    async with database.session_scope() as session:
        payments = await session.scalar(select(func.count()).select_from(Payment).where(Payment.user_id == user_id))
        subscriptions = await session.scalar(
            select(func.count()).select_from(Subscription).where(Subscription.user_id == user_id))
    await database.dispose()
    assert (payments, subscriptions, everything.call_count) == (0, 0, 0)


@pytest.mark.asyncio
async def test_an_active_account_still_checks_out_with_enforcement_on(api):
    client, snap, answers, everything = api
    snap.restricted = {str(uuid.uuid4())}  # someone else
    plan = await _committed_plan(BillingInterval.ONE_TIME)
    answers[("POST", "/orders")] = httpx.Response(200, json={"id": "order_active", "amount": plan.amount, "currency": "INR"})

    response = client.post("/api/v1/checkout/order", json={"plan_id": str(plan.id)}, headers=_token(uuid.uuid4()))

    assert response.status_code == 201, response.text
    assert response.json()["data"]["order_id"] == "order_active" and everything.call_count == 1


def test_cancelling_stays_available_to_a_restricted_account(api):
    client, snap, _, everything = api
    user_id = uuid.uuid4()
    snap.restricted = {str(user_id)}
    response = client.post("/api/v1/subscription/cancel", json={"cancel_at_period_end": False}, headers=_token(user_id))
    assert _code(response) not in ("ACCOUNT_RESTRICTED", "TEMPORARILY_UNAVAILABLE"), response.text
    assert client.get("/api/v1/subscription", headers=_token(user_id)).status_code != 403


# ----------------------------------------------------------------------------------------------- webhooks
async def _committed_plan(interval: BillingInterval = BillingInterval.MONTHLY, trial_days: int = 0) -> Plan:
    async with database.session_scope() as session:
        plan = await PlanRepository(session).create(Plan(
            slug=f"h1-{uuid.uuid4().hex[:12]}", name="Pro", amount=199900, currency="INR",
            billing_interval=interval, trial_days=trial_days))
    await database.dispose()
    return plan


async def _subscription(db_session, *, status: SubscriptionStatus, mode: RenewalMode = RenewalMode.AUTO,
                        trial_end=None, user_id: uuid.UUID | None = None) -> Subscription:
    plan = await PlanRepository(db_session).create(Plan(
        slug=f"h1-{uuid.uuid4().hex[:12]}", name="Pro", amount=199900, currency="INR",
        billing_interval=BillingInterval.MONTHLY))
    return await SubscriptionRepository(db_session).create(Subscription(
        user_id=user_id or uuid.uuid4(), plan_id=plan.id, status=status, renewal_mode=mode, trial_end=trial_end,
        provider_subscription_id=f"sub_h1_{uuid.uuid4().hex[:10]}" if mode == RenewalMode.AUTO else None))


def _service(db_session, razorpay: FakeRazorpay, publisher: FakeEventPublisher | None = None) -> SubscriptionService:
    return SubscriptionService(
        plan_repo=PlanRepository(db_session), subscription_repo=SubscriptionRepository(db_session),
        audit_log_repo=AuditLogRepository(db_session), razorpay=razorpay,
        event_publisher=publisher or FakeEventPublisher(), settings=get_settings())


async def _actions(db_session, sub: Subscription) -> list[str]:
    return list(await db_session.scalars(select(AuditLog.action).where(AuditLog.entity_id == sub.id)))


@pytest.mark.asyncio
@pytest.mark.parametrize("how", HOW_RESTRICTED)
async def test_an_authorised_mandate_is_cancelled_not_activated_for_a_restricted_owner(db_session, snapshot, how):
    """A checkout opened with a pre-lock token and authorised after the deletion's cancellation step."""
    sub = await _subscription(db_session, status=SubscriptionStatus.PENDING)
    snapshot.restricted = {str(sub.user_id)}
    razorpay = FakeRazorpay(status="authenticated")

    events = await _service(db_session, razorpay).mark_authenticated(provider_subscription_id=sub.provider_subscription_id)

    assert events == []  # never activated, so nothing to announce or to withdraw
    await db_session.refresh(sub)
    assert sub.status == SubscriptionStatus.CANCELLED
    assert razorpay.calls_for(sub.provider_subscription_id) == ["fetch_subscription", "cancel_subscription"]
    assert "subscription.activation_refused_account_restricted" in await _actions(db_session, sub)


@pytest.mark.asyncio
async def test_a_trial_converting_for_a_restricted_owner_is_cancelled_and_its_entitlement_withdrawn(db_session, snapshot):
    sub = await _subscription(db_session, status=SubscriptionStatus.TRIAL)
    snapshot.restricted = {str(sub.user_id)}
    razorpay = FakeRazorpay(status="active")

    events = await _service(db_session, razorpay).mark_activated(
        provider_subscription_id=sub.provider_subscription_id, current_period_end=None)

    assert any(isinstance(e, SubscriptionCancelledEvent) for e in events)
    assert not any(isinstance(e, SubscriptionActivatedEvent) for e in events)
    await db_session.refresh(sub)
    assert sub.status == SubscriptionStatus.CANCELLED and "cancel_subscription" in razorpay.calls_for(sub.provider_subscription_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", [SubscriptionStatus.CANCELLED, SubscriptionStatus.EXPIRED])
async def test_a_late_activation_webhook_never_revives_a_terminal_subscription(db_session, snapshot, terminal):
    """Even after the tombstone window (owner no longer in the snapshot): the deletion cancelled it, so it stays."""
    sub = await _subscription(db_session, status=terminal)
    razorpay = FakeRazorpay(status="active")

    events = await _service(db_session, razorpay).mark_activated(
        provider_subscription_id=sub.provider_subscription_id, current_period_end=None)

    assert events == [] and razorpay.calls == []
    await db_session.refresh(sub)
    assert sub.status == terminal
    assert "subscription.activation_ignored_terminal" in await _actions(db_session, sub)


@pytest.mark.asyncio
async def test_a_manual_first_payment_never_activates_a_restricted_owners_subscription(db_session, snapshot):
    sub = await _subscription(db_session, status=SubscriptionStatus.PENDING, mode=RenewalMode.MANUAL)
    snapshot.restricted = {str(sub.user_id)}
    razorpay = FakeRazorpay()

    events = await _service(db_session, razorpay).handle_manual_payment_captured(
        subscription_id=sub.id, payment_id=uuid.uuid4(), plan_id=sub.plan_id, amount=199900, currency="INR")

    assert events == [] and razorpay.calls == []  # a MANUAL subscription has no mandate to cancel
    await db_session.refresh(sub)
    assert sub.status == SubscriptionStatus.CANCELLED


@pytest.mark.asyncio
async def test_unknown_restriction_state_defers_the_webhook_and_changes_nothing(db_session, snapshot):
    sub = await _subscription(db_session, status=SubscriptionStatus.PENDING)
    snapshot.restricted = None
    razorpay = FakeRazorpay()

    with pytest.raises(RestrictionUnknown):  # payment_outbox_worker retries it with backoff
        await _service(db_session, razorpay).mark_authenticated(provider_subscription_id=sub.provider_subscription_id)

    await db_session.refresh(sub)
    assert sub.status == SubscriptionStatus.PENDING and razorpay.calls == []


@pytest.mark.asyncio
async def test_an_active_owner_is_activated_exactly_as_before(db_session, snapshot):
    sub = await _subscription(db_session, status=SubscriptionStatus.PENDING)
    snapshot.restricted = {str(uuid.uuid4())}
    razorpay = FakeRazorpay()

    events = await _service(db_session, razorpay).mark_authenticated(provider_subscription_id=sub.provider_subscription_id)

    assert any(isinstance(e, SubscriptionActivatedEvent) for e in events) and razorpay.calls == []
    await db_session.refresh(sub)
    assert sub.status == SubscriptionStatus.ACTIVE


# ------------------------------------------------------------------------------- full outbox webhook path
#: Subscriptions these tests COMMIT. They are removed afterwards: the worker sweeps (here and in other test files)
#: are table-wide, so a leftover PENDING or past-due row would be swept by an unrelated test later.
_COMMITTED: list[uuid.UUID] = []


@pytest_asyncio.fixture
async def outbox():
    async with database.session_scope() as session:
        await session.execute(text("DELETE FROM payment.webhook_events"))
    await payment_outbox_worker.rabbitmq_client.connect()
    yield
    await payment_outbox_worker.rabbitmq_client.close()
    async with database.session_scope() as session:
        await session.execute(text("DELETE FROM payment.webhook_events"))
        if _COMMITTED:
            ids = list(_COMMITTED)
            await session.execute(text("DELETE FROM payment.audit_log WHERE entity_id = ANY(:ids)"), {"ids": ids})
            await session.execute(text("DELETE FROM payment.subscriptions WHERE id = ANY(:ids)"), {"ids": ids})
    _COMMITTED.clear()
    await database.dispose()


async def _committed_subscription(*, status: SubscriptionStatus) -> Subscription:
    plan = await _committed_plan()
    async with database.session_scope() as session:
        sub = await SubscriptionRepository(session).create(Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=status, renewal_mode=RenewalMode.AUTO,
            provider_subscription_id=f"sub_h1_{uuid.uuid4().hex[:10]}"))
    _COMMITTED.append(sub.id)
    return sub


async def _webhook(event_type: str, provider_subscription_id: str) -> uuid.UUID:
    payload = {"event": event_type, "payload": {"subscription": {"entity": {"id": provider_subscription_id}}}}
    async with database.session_scope() as session:
        event = await WebhookEventRepository(session).create_if_not_duplicate(
            provider_event_id=f"evt_{uuid.uuid4().hex[:12]}", event_type=event_type, payload=payload,
            payload_fingerprint=uuid.uuid4().hex)
        return event.id


async def _state(sub_id, event_id):
    async with database.session_scope() as session:
        sub = await SubscriptionRepository(session).get_by_id(sub_id)
        event = await session.get(WebhookEvent, event_id)
        return sub.status, event.processing_status, event.publish_attempts


@pytest.mark.asyncio
async def test_the_outbox_cancels_instead_of_activating_and_retries_while_state_is_unknown(outbox, snapshot):
    restricted = await _committed_subscription(status=SubscriptionStatus.PENDING)
    unknown = await _committed_subscription(status=SubscriptionStatus.PENDING)
    snapshot.restricted = {str(restricted.user_id)}
    razorpay = FakeRazorpay()

    first = await _webhook("subscription.authenticated", restricted.provider_subscription_id)
    await payment_outbox_worker.run_once(settings=get_settings(), razorpay=razorpay)
    assert await _state(restricted.id, first) == (SubscriptionStatus.CANCELLED, ProcessingStatus.PUBLISHED, 0)
    assert "cancel_subscription" in razorpay.calls_for(restricted.provider_subscription_id)

    snapshot.restricted = None
    second = await _webhook("subscription.authenticated", unknown.provider_subscription_id)
    await payment_outbox_worker.run_once(settings=get_settings(), razorpay=razorpay)
    status, processing, attempts = await _state(unknown.id, second)
    assert status == SubscriptionStatus.PENDING and processing == ProcessingStatus.PENDING and attempts == 1
    assert razorpay.calls_for(unknown.provider_subscription_id) == []


# ------------------------------------------------------------------------------- plan-change sweep
@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["restricted", "unknown"])
async def test_a_due_plan_change_creates_no_new_mandate_for_a_restricted_owner(outbox, snapshot, state):
    old_plan, new_plan = await _committed_plan(), await _committed_plan()
    async with database.session_scope() as session:
        sub = await SubscriptionRepository(session).create(Subscription(
            user_id=uuid.uuid4(), plan_id=old_plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.AUTO,
            provider_subscription_id=f"sub_h1_{uuid.uuid4().hex[:10]}", pending_plan_id=new_plan.id,
            current_period_end=datetime.now(timezone.utc) - timedelta(minutes=5)))
    _COMMITTED.append(sub.id)
    snapshot.restricted = {str(sub.user_id)} if state == "restricted" else None
    razorpay = FakeRazorpay(status="active")

    await subscription_worker.run_once(settings=get_settings(), razorpay=razorpay)

    assert razorpay.calls_for(sub.provider_subscription_id) == []  # old mandate untouched, no new one made from it
    async with database.session_scope() as session:
        fresh = await SubscriptionRepository(session).get_by_id(sub.id)
        newer = await session.scalar(select(func.count()).select_from(Subscription).where(
            Subscription.user_id == sub.user_id, Subscription.id != sub.id))
    assert fresh.status == SubscriptionStatus.ACTIVE and fresh.pending_plan_id == new_plan.id and newer == 0
