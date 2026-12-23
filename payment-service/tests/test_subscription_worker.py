"""End-to-end tests for `subscription_worker`'s two sweeps: missed-webhook
reconciliation and period-end cancellation enforcement. Real Postgres +
real RabbitMQ (observer), `respx` for Razorpay HTTP.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
import respx
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import BillingInterval, RenewalMode, SubscriptionStatus
from app.models.plan import Plan
from app.models.subscription import Subscription
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.services.subscription_service import SubscriptionService
from app.workers import subscription_worker
from sendlo_shared.event_bus import BaseEvent, EventConsumer
from sendlo_shared.rabbitmq import RabbitMQClient

RABBITMQ_URL = get_settings().rabbitmq_url
BASE_URL = "https://api.razorpay.com/v1"


@pytest_asyncio.fixture(autouse=True)
async def _fresh_rabbitmq_connection():
    await subscription_worker.rabbitmq_client.connect()
    yield
    await subscription_worker.rabbitmq_client.close()
    # `database`'s async engine is a module-level singleton pooling
    # connections bound to whichever event loop first used them —
    # pytest-asyncio gives each test its own loop, so a connection from a
    # previous test's (now-closed) loop must never be reused. Disposing
    # forces the next test's first use to open a fresh connection in its
    # own loop instead.
    await database.dispose()


async def _make_plan() -> Plan:
    async with database.session_scope() as session:
        return await PlanRepository(session).create(
            Plan(slug=f"p-{uuid.uuid4().hex[:12]}", name="Pro", amount=199900, currency="INR", billing_interval=BillingInterval.MONTHLY)
        )


async def _make_subscription(*, plan_id, **overrides) -> Subscription:
    async with database.session_scope() as session:
        return await SubscriptionRepository(session).create(Subscription(plan_id=plan_id, **overrides))


async def _backdate_updated_at(subscription_id: uuid.UUID, *, hours_ago: int) -> None:
    async with database.session_scope() as session:
        await session.execute(
            text("UPDATE payment.subscriptions SET updated_at = :ts WHERE id = :id"),
            {"ts": datetime.now(timezone.utc) - timedelta(hours=hours_ago), "id": subscription_id},
        )


async def _bind_observer(routing_keys: list[str]) -> tuple[RabbitMQClient, list[BaseEvent]]:
    rabbitmq_client = RabbitMQClient(RABBITMQ_URL)
    await rabbitmq_client.connect()
    consumer = EventConsumer(rabbitmq_client)
    received: list[BaseEvent] = []

    async def handler(event):
        received.append(event)

    await consumer.consume(
        queue_name=f"test-subscription-worker-observer-{uuid.uuid4().hex[:8]}", routing_keys=routing_keys, handler=handler
    )
    return rabbitmq_client, received


@pytest.mark.asyncio
@respx.mock
async def test_stuck_pending_subscription_is_reconciled_to_active():
    respx.get(url__regex=rf"{BASE_URL}/subscriptions/.*").mock(
        return_value=httpx.Response(200, json={"status": "active"})
    )
    plan = await _make_plan()
    subscription = await _make_subscription(
        plan_id=plan.id, user_id=uuid.uuid4(), provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}",
        status=SubscriptionStatus.PENDING,
    )
    await _backdate_updated_at(subscription.id, hours_ago=2)

    observer, received = await _bind_observer(["subscription.activated", "entitlement.changed"])
    settings = get_settings().model_copy(update={"subscription_reconcile_grace_minutes": 60})

    touched = await subscription_worker.run_once(settings=settings)

    await asyncio.sleep(0.5)

    assert touched >= 1  # table-wide sweep; other leftover stuck rows may also be counted
    async with database.session_scope() as session:
        refreshed = await SubscriptionRepository(session).get_by_id(subscription.id)
        assert refreshed.status == SubscriptionStatus.ACTIVE
    assert {e.event_name for e in received} == {"subscription.activated", "entitlement.changed"}
    await observer.close()


@pytest.mark.asyncio
@respx.mock
async def test_a_razorpay_failure_on_one_stuck_row_does_not_abort_the_whole_sweep():
    """Real bug, caught running the live container (not hypothetical): a
    stuck row whose `provider_subscription_id` Razorpay no longer
    recognizes (404) used to raise out of `_reconcile_stuck_subscription`
    with no per-item handling, crashing the entire sweep pass — and, in
    `run_forever`, the whole worker process. This asserts the fix: one
    failing row is skipped, and every other stuck row in the same batch
    still gets reconciled."""
    plan = await _make_plan()

    unrecognized = await _make_subscription(
        plan_id=plan.id, user_id=uuid.uuid4(), provider_subscription_id=f"sub_gone_{uuid.uuid4().hex[:8]}",
        status=SubscriptionStatus.PENDING,
    )
    await _backdate_updated_at(unrecognized.id, hours_ago=2)

    reconcilable = await _make_subscription(
        plan_id=plan.id, user_id=uuid.uuid4(), provider_subscription_id=f"sub_ok_{uuid.uuid4().hex[:8]}",
        status=SubscriptionStatus.PENDING,
    )
    await _backdate_updated_at(reconcilable.id, hours_ago=2)

    respx.get(f"{BASE_URL}/subscriptions/{unrecognized.provider_subscription_id}").mock(
        return_value=httpx.Response(404, json={"error": {"description": "no Route matched with those values"}})
    )
    respx.get(f"{BASE_URL}/subscriptions/{reconcilable.provider_subscription_id}").mock(
        return_value=httpx.Response(200, json={"status": "active"})
    )
    # Defensive catch-all, same reasoning as the other sweep tests in this
    # file: an unrelated leftover stuck row from a prior run of THIS SAME
    # test (real `database` singleton, not rolled back) could otherwise get
    # swept in the same pass and hit an unmocked request.
    respx.get(url__regex=rf"{BASE_URL}/subscriptions/.*").mock(return_value=httpx.Response(200, json={"status": "active"}))

    settings = get_settings().model_copy(update={"subscription_reconcile_grace_minutes": 60})
    touched = await subscription_worker.run_once(settings=settings)  # must not raise

    assert touched >= 1
    async with database.session_scope() as session:
        repo = SubscriptionRepository(session)
        assert (await repo.get_by_id(unrecognized.id)).status == SubscriptionStatus.PENDING  # left alone, not crashed on
        assert (await repo.get_by_id(reconcilable.id)).status == SubscriptionStatus.ACTIVE  # still reconciled


@pytest.mark.asyncio
async def test_recently_updated_pending_subscription_is_left_alone():
    plan = await _make_plan()
    subscription = await _make_subscription(
        plan_id=plan.id, user_id=uuid.uuid4(), provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}",
        status=SubscriptionStatus.PENDING,
    )
    settings = get_settings().model_copy(update={"subscription_reconcile_grace_minutes": 60})

    await subscription_worker.run_once(settings=settings)

    async with database.session_scope() as session:
        refreshed = await SubscriptionRepository(session).get_by_id(subscription.id)
        assert refreshed.status == SubscriptionStatus.PENDING  # untouched, not yet stuck


@pytest.mark.asyncio
@respx.mock
async def test_period_end_cancellation_is_enforced_once_period_has_passed():
    cancel_route = respx.post(url__regex=rf"{BASE_URL}/subscriptions/.*/cancel").mock(
        return_value=httpx.Response(200, json={"status": "cancelled"})
    )
    # Defensive catch-all: `run_once` also runs the missed-webhook
    # reconciliation sweep in the same pass, which would GET any OTHER
    # stuck row left over from a prior run — mock it so an unrelated
    # leftover row can't turn this test flaky.
    respx.get(url__regex=rf"{BASE_URL}/subscriptions/.*").mock(return_value=httpx.Response(200, json={"status": "cancelled"}))
    plan = await _make_plan()
    subscription = await _make_subscription(
        plan_id=plan.id, user_id=uuid.uuid4(), provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}",
        status=SubscriptionStatus.ACTIVE, cancel_at_period_end=True,
        current_period_end=datetime.now(timezone.utc) - timedelta(minutes=5),
    )

    observer, received = await _bind_observer(["subscription.cancelled", "entitlement.changed"])
    touched = await subscription_worker.run_once(settings=get_settings())

    await asyncio.sleep(0.5)

    assert touched >= 1
    assert cancel_route.called
    async with database.session_scope() as session:
        refreshed = await SubscriptionRepository(session).get_by_id(subscription.id)
        assert refreshed.status == SubscriptionStatus.CANCELLED
    assert {e.event_name for e in received} == {"subscription.cancelled", "entitlement.changed"}
    await observer.close()


@pytest.mark.asyncio
@respx.mock
async def test_stuck_manual_pending_row_does_not_break_auto_reconciliation_in_same_batch():
    """The concrete bug found during planning: `list_stuck_for_reconciliation`
    used to return MANUAL rows too, and this sweep calls
    `fetch_subscription(provider_subscription_id=...)` on every row it's
    given — a MANUAL row's `provider_subscription_id` is always NULL, which
    would 4xx and (no per-item try/except) break reconciliation for every
    OTHER row in the same batch. This test fails against the pre-fix
    behavior and passes once MANUAL rows are excluded from that query."""
    respx.get(url__regex=rf"{BASE_URL}/subscriptions/.*").mock(
        return_value=httpx.Response(200, json={"status": "active"})
    )
    plan = await _make_plan()
    stuck_auto = await _make_subscription(
        plan_id=plan.id, user_id=uuid.uuid4(), provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}",
        status=SubscriptionStatus.PENDING,
    )
    await _backdate_updated_at(stuck_auto.id, hours_ago=2)

    # A MANUAL row stuck in the same batch, provider_subscription_id=None —
    # this is what would have crashed the whole sweep pass before the fix.
    async with database.session_scope() as session:
        stuck_manual = await SubscriptionRepository(session).create(
            Subscription(plan_id=plan.id, user_id=uuid.uuid4(), status=SubscriptionStatus.PENDING, renewal_mode=RenewalMode.MANUAL)
        )
    await _backdate_updated_at(stuck_manual.id, hours_ago=2)

    settings = get_settings().model_copy(update={"subscription_reconcile_grace_minutes": 60})
    touched = await subscription_worker.run_once(settings=settings)

    assert touched >= 1  # the AUTO row was actually reconciled, not skipped by a crash
    async with database.session_scope() as session:
        refreshed_auto = await SubscriptionRepository(session).get_by_id(stuck_auto.id)
        assert refreshed_auto.status == SubscriptionStatus.ACTIVE
        # The MANUAL row is untouched by THIS sweep — it has its own sweep below.
        refreshed_manual = await SubscriptionRepository(session).get_by_id(stuck_manual.id)
        assert refreshed_manual.status == SubscriptionStatus.PENDING


@pytest.mark.asyncio
async def test_abandoned_manual_pending_order_is_expired():
    plan = await _make_plan()
    subscription = await _make_subscription(
        plan_id=plan.id, user_id=uuid.uuid4(), status=SubscriptionStatus.PENDING, renewal_mode=RenewalMode.MANUAL
    )
    async with database.session_scope() as session:
        await session.execute(
            text("UPDATE payment.subscriptions SET created_at = :ts WHERE id = :id"),
            {"ts": datetime.now(timezone.utc) - timedelta(hours=2), "id": subscription.id},
        )

    observer, received = await _bind_observer(["subscription.expired", "entitlement.changed"])
    settings = get_settings().model_copy(update={"manual_checkout_abandon_minutes": 60})

    touched = await subscription_worker.run_once(settings=settings)
    await asyncio.sleep(0.5)

    assert touched >= 1
    async with database.session_scope() as session:
        refreshed = await SubscriptionRepository(session).get_by_id(subscription.id)
        assert refreshed.status == SubscriptionStatus.EXPIRED
    assert {"subscription.expired", "entitlement.changed"}.issubset({e.event_name for e in received})
    await observer.close()


@pytest.mark.asyncio
async def test_recently_created_manual_pending_order_is_left_alone():
    plan = await _make_plan()
    subscription = await _make_subscription(
        plan_id=plan.id, user_id=uuid.uuid4(), status=SubscriptionStatus.PENDING, renewal_mode=RenewalMode.MANUAL
    )
    settings = get_settings().model_copy(update={"manual_checkout_abandon_minutes": 60})

    await subscription_worker.run_once(settings=settings)

    async with database.session_scope() as session:
        refreshed = await SubscriptionRepository(session).get_by_id(subscription.id)
        assert refreshed.status == SubscriptionStatus.PENDING  # not yet abandoned


@pytest.mark.asyncio
async def test_manual_active_period_ended_enters_grace():
    plan = await _make_plan()
    subscription = await _make_subscription(
        plan_id=plan.id, user_id=uuid.uuid4(), status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL,
        current_period_end=datetime.now(timezone.utc) - timedelta(hours=1),
    )

    observer, received = await _bind_observer(["entitlement.changed", "subscription.past_due"])
    touched = await subscription_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    assert touched >= 1
    async with database.session_scope() as session:
        refreshed = await SubscriptionRepository(session).get_by_id(subscription.id)
        assert refreshed.status == SubscriptionStatus.PAST_DUE
        assert refreshed.grace_until is not None
    assert any(e.event_name == "entitlement.changed" and e.subscription_active is True for e in received)
    # Unified Notifications: the owner can be told the MANUAL renewal is due.
    ours = [e for e in received if e.subscription_id == str(subscription.id)]
    assert [e.event_name for e in ours] == ["entitlement.changed", "subscription.past_due"]
    assert ours[1].renewal_mode == "MANUAL" and ours[1].previous_status == "ACTIVE"
    assert ours[1].grace_until == refreshed.grace_until
    await observer.close()


@pytest.mark.asyncio
async def test_manual_grace_expired_transitions_to_expired():
    plan = await _make_plan()
    subscription = await _make_subscription(
        plan_id=plan.id, user_id=uuid.uuid4(), status=SubscriptionStatus.PAST_DUE, renewal_mode=RenewalMode.MANUAL,
        grace_until=datetime.now(timezone.utc) - timedelta(minutes=1),
    )

    observer, received = await _bind_observer(["subscription.expired", "entitlement.changed"])
    touched = await subscription_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    assert touched >= 1
    async with database.session_scope() as session:
        refreshed = await SubscriptionRepository(session).get_by_id(subscription.id)
        assert refreshed.status == SubscriptionStatus.EXPIRED
        assert refreshed.grace_until is None
    assert {"subscription.expired", "entitlement.changed"}.issubset({e.event_name for e in received})
    await observer.close()


@pytest.mark.asyncio
async def test_an_exception_in_one_manual_sweep_does_not_abort_later_sweeps_in_the_same_pass():
    """None of the three MANUAL-only sweeps (abandoned order, enter grace,
    grace expiry) call Razorpay, so unlike the reconciliation sweep they
    can't fail on a 404 — but a bug or an unexpected row state could still
    raise mid-loop, and until now that would silently abort every sweep
    that runs after it in the same `run_once` pass (they share one
    function body, no isolation between them). This forces exactly that:
    the abandoned-order sweep's own service call raises for its one row,
    and asserts the two grace sweeps still ran afterwards in the same
    pass."""
    plan = await _make_plan()
    abandoned = await _make_subscription(
        plan_id=plan.id, user_id=uuid.uuid4(), status=SubscriptionStatus.PENDING, renewal_mode=RenewalMode.MANUAL
    )
    async with database.session_scope() as session:
        await session.execute(
            text("UPDATE payment.subscriptions SET created_at = :ts WHERE id = :id"),
            {"ts": datetime.now(timezone.utc) - timedelta(hours=2), "id": abandoned.id},
        )
    entering_grace = await _make_subscription(
        plan_id=plan.id, user_id=uuid.uuid4(), status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL,
        current_period_end=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    expiring_from_grace = await _make_subscription(
        plan_id=plan.id, user_id=uuid.uuid4(), status=SubscriptionStatus.PAST_DUE, renewal_mode=RenewalMode.MANUAL,
        grace_until=datetime.now(timezone.utc) - timedelta(minutes=1),
    )

    settings = get_settings().model_copy(update={"manual_checkout_abandon_minutes": 60})
    with patch.object(SubscriptionService, "mark_manual_abandoned", side_effect=ValueError("boom")):
        touched = await subscription_worker.run_once(settings=settings)

    assert touched >= 2  # the two grace-sweep rows, despite the abandoned sweep blowing up first
    async with database.session_scope() as session:
        repo = SubscriptionRepository(session)
        assert (await repo.get_by_id(abandoned.id)).status == SubscriptionStatus.PENDING  # left alone, not crashed on
        assert (await repo.get_by_id(entering_grace.id)).status == SubscriptionStatus.PAST_DUE  # later sweep still ran
        assert (await repo.get_by_id(expiring_from_grace.id)).status == SubscriptionStatus.EXPIRED  # later sweep still ran


@pytest.mark.asyncio
@respx.mock
async def test_auto_plan_change_due_cancels_old_and_creates_new():
    # This sweep is table-wide — other leftover rows from prior runs of
    # THIS SAME test (worker tests use the real `database` singleton, not
    # the rollback fixture, so committed rows persist across runs) can
    # also match and get swept in the same pass, each triggering its own
    # `create_subscription` call. A fixed response `id` would collide on
    # the unique `provider_subscription_id` index the moment more than one
    # gets created in one pass (confirmed — it did) — a `side_effect`
    # generating a fresh id per actual call avoids that regardless of how
    # many rows this pass happens to touch.
    def _fresh_subscription_response(request):
        return httpx.Response(200, json={"id": f"sub_swept_{uuid.uuid4().hex[:8]}"})

    cancel_route = respx.post(url__regex=rf"{BASE_URL}/subscriptions/.*/cancel").mock(return_value=httpx.Response(200, json={"status": "cancelled"}))
    respx.post(f"{BASE_URL}/plans").mock(side_effect=lambda request: httpx.Response(200, json={"id": f"plan_swept_{uuid.uuid4().hex[:8]}"}))
    respx.post(f"{BASE_URL}/subscriptions").mock(side_effect=_fresh_subscription_response)
    # Defensive catch-all, same reasoning as the period-end-cancellation
    # test above: an unrelated leftover stuck row from a prior run could
    # otherwise make this test flaky.
    respx.get(url__regex=rf"{BASE_URL}/subscriptions/.*").mock(return_value=httpx.Response(200, json={"status": "active"}))

    old_plan = await _make_plan()
    new_plan = await _make_plan()
    old_subscription = await _make_subscription(
        plan_id=old_plan.id, user_id=uuid.uuid4(), status=SubscriptionStatus.ACTIVE,
        provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}", pending_plan_id=new_plan.id,
        current_period_end=datetime.now(timezone.utc) - timedelta(minutes=5),
    )

    observer, received = await _bind_observer(["subscription.cancelled", "subscription.created", "entitlement.changed"])
    touched = await subscription_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    assert touched >= 1
    assert cancel_route.called
    async with database.session_scope() as session:
        refreshed_old = await SubscriptionRepository(session).get_by_id(old_subscription.id)
        assert refreshed_old.status == SubscriptionStatus.CANCELLED
        assert refreshed_old.pending_plan_id is None
        # This test's own new subscription specifically — scoped by user_id
        # rather than the mocked provider_subscription_id, since the sweep
        # may have created several rows in this pass (see above).
        new_subscription = await SubscriptionRepository(session).get_active_for_user(old_subscription.user_id)
        assert new_subscription is not None
        assert new_subscription.plan_id == new_plan.id

    event_names = {e.event_name for e in received}
    assert "subscription.cancelled" in event_names
    assert "subscription.created" in event_names
    await observer.close()


@pytest.mark.asyncio
async def test_pending_cancellation_not_yet_due_is_left_alone():
    plan = await _make_plan()
    subscription = await _make_subscription(
        plan_id=plan.id, user_id=uuid.uuid4(), provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}",
        status=SubscriptionStatus.ACTIVE, cancel_at_period_end=True,
        current_period_end=datetime.now(timezone.utc) + timedelta(days=1),
    )

    touched = await subscription_worker.run_once(settings=get_settings())

    async with database.session_scope() as session:
        refreshed = await SubscriptionRepository(session).get_by_id(subscription.id)
        assert refreshed.status == SubscriptionStatus.ACTIVE
        assert refreshed.cancel_at_period_end is True
