"""End-to-end tests for `subscription_worker`'s two sweeps: missed-webhook
reconciliation and period-end cancellation enforcement. Real Postgres +
real RabbitMQ (observer), `respx` for Razorpay HTTP.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
import respx
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import BillingInterval, SubscriptionStatus
from app.models.plan import Plan
from app.models.subscription import Subscription
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.workers import subscription_worker
from sendlo_shared.event_bus import BaseEvent, EventConsumer
from sendlo_shared.rabbitmq import RabbitMQClient

RABBITMQ_URL = "amqp://sendlo:sendlo@localhost:5672/"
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
