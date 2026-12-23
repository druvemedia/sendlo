"""End-to-end tests for `payment_outbox_worker`, against real Postgres and
real RabbitMQ (actual publish, actually consumed back to verify message
content) — not mocked. Razorpay HTTP is mocked via `respx` since none of
these handlers actually need to call Razorpay (Subscription webhooks only
read/write local state).

Deliberately does NOT use the `db_session` rollback fixture — the worker
opens its own session from the shared `database` singleton (a separate
connection), so test data must be genuinely committed to be visible to it.
Mirrors webhook-service's `test_outbox_worker.py` fixture pattern exactly.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import BillingInterval, PaymentStatus, ProcessingStatus, RenewalMode, SubscriptionStatus
from app.models.payment import Payment
from app.models.plan import Plan
from app.models.subscription import Subscription
from app.models.webhook_event import WebhookEvent
from app.repositories.payment_repository import PaymentRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.repositories.webhook_event_repository import WebhookEventRepository
from app.workers import payment_outbox_worker
from sendlo_shared.event_bus import BaseEvent, EventConsumer, PaymentSucceededEvent, SubscriptionRenewedEvent
from sendlo_shared.rabbitmq import RabbitMQClient

RABBITMQ_URL = get_settings().rabbitmq_url


@pytest_asyncio.fixture(autouse=True)
async def _clean_tables():
    async with database.session_scope() as session:
        await session.execute(text("DELETE FROM payment.webhook_events"))
    yield
    await database.dispose()


@pytest_asyncio.fixture(autouse=True)
async def _fresh_rabbitmq_connection():
    await payment_outbox_worker.rabbitmq_client.connect()
    yield
    await payment_outbox_worker.rabbitmq_client.close()


async def _make_plan() -> Plan:
    async with database.session_scope() as session:
        return await PlanRepository(session).create(
            Plan(
                slug=f"p-{uuid.uuid4().hex[:12]}", name="Pro", amount=199900, currency="INR",
                billing_interval=BillingInterval.MONTHLY,
            )
        )


async def _make_subscription(*, plan_id, status: SubscriptionStatus, provider_subscription_id: str) -> Subscription:
    async with database.session_scope() as session:
        return await SubscriptionRepository(session).create(
            Subscription(
                user_id=uuid.uuid4(), plan_id=plan_id, status=status,
                provider_subscription_id=provider_subscription_id,
            )
        )


async def _create_committed_webhook_event(*, event_type: str, payload: dict) -> uuid.UUID:
    async with database.session_scope() as session:
        repo = WebhookEventRepository(session)
        event = await repo.create_if_not_duplicate(
            event_type=event_type, payload=payload, payload_fingerprint=uuid.uuid4().hex + uuid.uuid4().hex
        )
        assert event is not None
        return event.id


async def _fetch_webhook_event(event_id: uuid.UUID):
    async with database.session_scope() as session:
        return await session.get(WebhookEvent, event_id)


async def _bind_observer(routing_keys: list[str]) -> tuple[RabbitMQClient, list[BaseEvent]]:
    rabbitmq_client = RabbitMQClient(RABBITMQ_URL)
    await rabbitmq_client.connect()
    consumer = EventConsumer(rabbitmq_client)
    received: list[BaseEvent] = []

    async def handler(event):
        received.append(event)

    await consumer.consume(
        queue_name=f"test-payment-outbox-observer-{uuid.uuid4().hex[:8]}", routing_keys=routing_keys, handler=handler
    )
    return rabbitmq_client, received


@pytest.mark.asyncio
async def test_payment_captured_with_matching_order_publishes_succeeded():
    # `provider_order_id` has no unique constraint (only `provider_payment_id`
    # does) — a static literal here would let a stale row from an earlier
    # run of this exact test collide via `get_by_provider_order_id`'s
    # unordered lookup, silently updating the WRONG row.
    order_id = f"order_{uuid.uuid4().hex[:8]}"
    plan = await _make_plan()
    async with database.session_scope() as session:
        payment = await PaymentRepository(session).create(
            Payment(user_id=uuid.uuid4(), plan_id=plan.id, provider_order_id=order_id, amount=199900, currency="INR")
        )

    observer, received = await _bind_observer(["payment.succeeded"])
    event_id = await _create_committed_webhook_event(
        event_type="payment.captured",
        payload={"event": "payment.captured", "payload": {"payment": {"entity": {
            "id": f"pay_{uuid.uuid4().hex[:8]}", "order_id": order_id, "amount": 199900, "currency": "INR", "method": "card",
        }}}},
    )

    processed = await payment_outbox_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    # `run_once` sweeps the whole table; other test files/prior runs may
    # leave their own committed PENDING `payment.captured` rows behind
    # (e.g. `test_webhook_razorpay_api.py`'s API-level tests, which only
    # store a webhook row and never run a worker pass) — assert on OUR
    # specific event, not exact counts.
    assert processed >= 1
    matching = [e for e in received if e.payment_id == str(payment.id)]
    assert len(matching) == 1

    stored = await _fetch_webhook_event(event_id)
    assert stored.processing_status == ProcessingStatus.PUBLISHED

    async with database.session_scope() as session:
        refreshed = await PaymentRepository(session).get_by_id(payment.id)
        assert refreshed.status == PaymentStatus.CAPTURED

    await observer.close()


@pytest.mark.asyncio
async def test_payment_captured_with_no_matching_order_is_safe_no_op():
    event_id = await _create_committed_webhook_event(
        event_type="payment.captured",
        payload={"event": "payment.captured", "payload": {"payment": {"entity": {"id": "pay_orphan", "order_id": "order_never_existed", "amount": 100}}}},
    )

    processed = await payment_outbox_worker.run_once(settings=get_settings())
    assert processed >= 1

    stored = await _fetch_webhook_event(event_id)
    assert stored.processing_status == ProcessingStatus.PUBLISHED  # no error, just nothing to do


@pytest.mark.asyncio
async def test_subscription_authenticated_activates_no_trial_subscription():
    plan = await _make_plan()
    provider_subscription_id = f"sub_{uuid.uuid4().hex[:8]}"
    await _make_subscription(plan_id=plan.id, status=SubscriptionStatus.PENDING, provider_subscription_id=provider_subscription_id)

    observer, received = await _bind_observer(["subscription.activated", "entitlement.changed"])
    event_id = await _create_committed_webhook_event(
        event_type="subscription.authenticated",
        payload={"event": "subscription.authenticated", "payload": {"subscription": {"entity": {"id": provider_subscription_id}}}},
    )

    processed = await payment_outbox_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    assert processed >= 1
    event_names = {e.event_name for e in received}
    assert {"subscription.activated", "entitlement.changed"}.issubset(event_names)

    async with database.session_scope() as session:
        refreshed = await SubscriptionRepository(session).get_by_provider_subscription_id(provider_subscription_id)
        assert refreshed.status == SubscriptionStatus.ACTIVE

    stored = await _fetch_webhook_event(event_id)
    assert stored.processing_status == ProcessingStatus.PUBLISHED
    await observer.close()


@pytest.mark.asyncio
async def test_subscription_charged_cycle2_creates_payment_and_renews():
    plan = await _make_plan()
    provider_subscription_id = f"sub_{uuid.uuid4().hex[:8]}"
    await _make_subscription(plan_id=plan.id, status=SubscriptionStatus.ACTIVE, provider_subscription_id=provider_subscription_id)

    observer, received = await _bind_observer(["payment.succeeded", "subscription.renewed", "entitlement.changed"])
    current_end = int(datetime.now(timezone.utc).timestamp()) + 30 * 24 * 3600
    event_id = await _create_committed_webhook_event(
        event_type="subscription.charged",
        payload={
            "event": "subscription.charged",
            "payload": {
                "subscription": {"entity": {"id": provider_subscription_id, "current_end": current_end}},
                "payment": {"entity": {"id": f"pay_{uuid.uuid4().hex[:8]}", "amount": 199900, "currency": "INR", "method": "card"}},
            },
        },
    )

    processed = await payment_outbox_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    assert processed >= 1
    event_names = {e.event_name for e in received}
    assert event_names == {"payment.succeeded", "subscription.renewed", "entitlement.changed"}

    stored = await _fetch_webhook_event(event_id)
    assert stored.processing_status == ProcessingStatus.PUBLISHED
    await observer.close()


@pytest.mark.asyncio
async def test_subscription_charged_before_activation_still_records_payment_but_skips_renewal():
    """The cycle-1 dedup guard: a `subscription.charged` that arrives before
    `.authenticated`/`.activated` still creates the Payment row (a real
    charge did happen), but must NOT publish `SubscriptionRenewedEvent` —
    that would double up with `.authenticated`'s own entitlement-changing
    event once it's processed."""
    plan = await _make_plan()
    provider_subscription_id = f"sub_{uuid.uuid4().hex[:8]}"
    await _make_subscription(plan_id=plan.id, status=SubscriptionStatus.PENDING, provider_subscription_id=provider_subscription_id)

    observer, received = await _bind_observer(["payment.succeeded", "subscription.renewed"])
    await _create_committed_webhook_event(
        event_type="subscription.charged",
        payload={
            "event": "subscription.charged",
            "payload": {
                "subscription": {"entity": {"id": provider_subscription_id}},
                "payment": {"entity": {"id": f"pay_{uuid.uuid4().hex[:8]}", "amount": 199900, "currency": "INR"}},
            },
        },
    )

    processed = await payment_outbox_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    assert processed >= 1
    event_names = {e.event_name for e in received}
    assert event_names == {"payment.succeeded"}  # renewed event guarded out

    async with database.session_scope() as session:
        payments = await PaymentRepository(session).list_for_user(
            (await SubscriptionRepository(session).get_by_provider_subscription_id(provider_subscription_id)).user_id
        )
    assert len(payments) == 1
    await observer.close()


async def _make_manual_subscription(*, plan_id, status: SubscriptionStatus, **overrides) -> Subscription:
    async with database.session_scope() as session:
        return await SubscriptionRepository(session).create(
            Subscription(user_id=uuid.uuid4(), plan_id=plan_id, status=status, renewal_mode=RenewalMode.MANUAL, **overrides)
        )


@pytest.mark.asyncio
async def test_payment_captured_activates_pending_manual_subscription():
    plan = await _make_plan()
    subscription = await _make_manual_subscription(plan_id=plan.id, status=SubscriptionStatus.PENDING)
    order_id = f"order_{uuid.uuid4().hex[:8]}"
    async with database.session_scope() as session:
        await PaymentRepository(session).create(
            Payment(
                user_id=subscription.user_id, plan_id=plan.id, subscription_id=subscription.id,
                provider_order_id=order_id, amount=plan.amount, currency="INR",
            )
        )

    observer, received = await _bind_observer(["payment.succeeded", "subscription.activated", "entitlement.changed"])
    await _create_committed_webhook_event(
        event_type="payment.captured",
        payload={"event": "payment.captured", "payload": {"payment": {"entity": {
            "id": f"pay_{uuid.uuid4().hex[:8]}", "order_id": order_id, "amount": plan.amount, "currency": "INR", "method": "card",
        }}}},
    )

    processed = await payment_outbox_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    assert processed >= 1
    event_names = {e.event_name for e in received}
    assert {"payment.succeeded", "subscription.activated", "entitlement.changed"}.issubset(event_names)

    async with database.session_scope() as session:
        refreshed = await SubscriptionRepository(session).get_by_id(subscription.id)
        assert refreshed.status == SubscriptionStatus.ACTIVE
        assert refreshed.current_period_end is not None
    await observer.close()


@pytest.mark.asyncio
async def test_payment_captured_renews_active_manual_subscription_additively():
    plan = await _make_plan()
    old_end = datetime.now(timezone.utc) + timedelta(days=5)
    subscription = await _make_manual_subscription(
        plan_id=plan.id, status=SubscriptionStatus.ACTIVE, current_period_end=old_end
    )
    order_id = f"order_{uuid.uuid4().hex[:8]}"
    async with database.session_scope() as session:
        await PaymentRepository(session).create(
            Payment(
                user_id=subscription.user_id, plan_id=plan.id, subscription_id=subscription.id,
                provider_order_id=order_id, amount=plan.amount, currency="INR",
            )
        )

    observer, received = await _bind_observer(["subscription.renewed", "entitlement.changed"])
    await _create_committed_webhook_event(
        event_type="payment.captured",
        payload={"event": "payment.captured", "payload": {"payment": {"entity": {
            "id": f"pay_{uuid.uuid4().hex[:8]}", "order_id": order_id, "amount": plan.amount, "currency": "INR",
        }}}},
    )

    processed = await payment_outbox_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    assert processed >= 1
    assert {"subscription.renewed", "entitlement.changed"}.issubset({e.event_name for e in received})

    async with database.session_scope() as session:
        refreshed = await SubscriptionRepository(session).get_by_id(subscription.id)
        # Extended from the OLD end date, not reset to "now + 1 month".
        assert refreshed.current_period_end > old_end
    await observer.close()


@pytest.mark.asyncio
async def test_refund_processed_flips_payment_to_refunded_and_publishes():
    plan = await _make_plan()
    async with database.session_scope() as session:
        payment = await PaymentRepository(session).create(
            Payment(
                user_id=uuid.uuid4(), plan_id=plan.id, provider_payment_id=f"pay_{uuid.uuid4().hex[:8]}",
                amount=199900, currency="INR", status=PaymentStatus.CAPTURED,
            )
        )

    observer, received = await _bind_observer(["payment.refunded"])
    await _create_committed_webhook_event(
        event_type="refund.processed",
        payload={"event": "refund.processed", "payload": {"refund": {"entity": {"payment_id": payment.provider_payment_id, "amount": 199900}}}},
    )

    processed = await payment_outbox_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    assert processed >= 1
    matching = [e for e in received if e.payment_id == str(payment.id)]
    assert len(matching) == 1
    assert matching[0].is_partial is False

    async with database.session_scope() as session:
        refreshed = await PaymentRepository(session).get_by_id(payment.id)
        assert refreshed.status == PaymentStatus.REFUNDED
    await observer.close()


@pytest.mark.asyncio
async def test_dispute_created_publishes_without_changing_payment_status():
    plan = await _make_plan()
    async with database.session_scope() as session:
        payment = await PaymentRepository(session).create(
            Payment(
                user_id=uuid.uuid4(), plan_id=plan.id, provider_payment_id=f"pay_{uuid.uuid4().hex[:8]}",
                amount=199900, currency="INR", status=PaymentStatus.CAPTURED,
            )
        )

    observer, received = await _bind_observer(["payment.dispute_created"])
    await _create_committed_webhook_event(
        event_type="payment.dispute.created",
        payload={
            "event": "payment.dispute.created",
            "payload": {"dispute": {"entity": {"payment_id": payment.provider_payment_id, "amount": 199900, "reason_code": "fraudulent"}}},
        },
    )

    processed = await payment_outbox_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    assert processed >= 1
    matching = [e for e in received if e.payment_id == str(payment.id)]
    assert len(matching) == 1
    assert matching[0].reason == "fraudulent"

    async with database.session_scope() as session:
        refreshed = await PaymentRepository(session).get_by_id(payment.id)
        assert refreshed.status == PaymentStatus.CAPTURED  # unchanged — recording only
    await observer.close()


@pytest.mark.asyncio
async def test_unknown_event_type_is_marked_published_with_no_domain_events():
    event_id = await _create_committed_webhook_event(
        event_type="some.unhandled.event", payload={"event": "some.unhandled.event", "payload": {}}
    )

    processed = await payment_outbox_worker.run_once(settings=get_settings())
    assert processed >= 1

    stored = await _fetch_webhook_event(event_id)
    assert stored.processing_status == ProcessingStatus.PUBLISHED


async def _make_active_auto_subscription(*, plan_id, provider_subscription_id: str, period_end: datetime) -> Subscription:
    async with database.session_scope() as session:
        return await SubscriptionRepository(session).create(
            Subscription(
                user_id=uuid.uuid4(), plan_id=plan_id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.AUTO,
                provider_subscription_id=provider_subscription_id, current_period_end=period_end,
            )
        )


def _pending_webhook(provider_subscription_id: str) -> dict:
    return {"event": "subscription.pending", "payload": {"subscription": {"entity": {"id": provider_subscription_id}}}}


@pytest.mark.asyncio
async def test_subscription_pending_publishes_entitlement_then_past_due():
    """Unified Notifications: a failed AUTO renewal charge reaches the bus as `subscription.past_due`, carrying
    what the notification needs, with the entitlement snapshot still published first."""
    plan = await _make_plan()
    provider_id = f"sub_{uuid.uuid4().hex[:8]}"
    period_end = datetime.now(timezone.utc) - timedelta(hours=1)
    subscription = await _make_active_auto_subscription(
        plan_id=plan.id, provider_subscription_id=provider_id, period_end=period_end
    )

    observer, received = await _bind_observer(["entitlement.changed", "subscription.past_due"])
    event_id = await _create_committed_webhook_event(event_type="subscription.pending", payload=_pending_webhook(provider_id))

    await payment_outbox_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    ours = [e for e in received if getattr(e, "subscription_id", None) == str(subscription.id)]
    assert [e.event_name for e in ours] == ["entitlement.changed", "subscription.past_due"]
    past_due = ours[1]
    assert past_due.user_id == str(subscription.user_id)
    assert past_due.previous_status == "ACTIVE"
    assert past_due.renewal_mode == "AUTO"
    assert past_due.amount == 199900 and past_due.plan_name == "Pro"
    assert past_due.current_period_end == period_end
    assert past_due.grace_until is not None and past_due.grace_until > period_end

    assert (await _fetch_webhook_event(event_id)).processing_status == ProcessingStatus.PUBLISHED
    async with database.session_scope() as session:
        refreshed = await SubscriptionRepository(session).get_by_id(subscription.id)
        assert refreshed.status == SubscriptionStatus.PAST_DUE
        assert past_due.grace_until == refreshed.grace_until
    await observer.close()


@pytest.mark.asyncio
async def test_a_failed_past_due_publish_never_undoes_the_transition(monkeypatch):
    """If the broker refuses `subscription.past_due`, the subscription still becomes PAST_DUE (access follows
    the grace window), the entitlement snapshot already went out, and the webhook row is scheduled for retry like
    any publish failure. Known limit, unchanged from before this event existed: the retry finds the row already
    PAST_DUE and publishes nothing, so that notification is not sent."""
    plan = await _make_plan()
    provider_id = f"sub_{uuid.uuid4().hex[:8]}"
    subscription = await _make_active_auto_subscription(
        plan_id=plan.id, provider_subscription_id=provider_id, period_end=datetime.now(timezone.utc)
    )
    observer, received = await _bind_observer(["entitlement.changed", "subscription.past_due"])
    event_id = await _create_committed_webhook_event(event_type="subscription.pending", payload=_pending_webhook(provider_id))

    real_publish = payment_outbox_worker.event_publisher.publish

    async def refuse_past_due(event):
        if event.event_name == "subscription.past_due":
            raise RuntimeError("broker refused the message")
        await real_publish(event)

    monkeypatch.setattr(payment_outbox_worker.event_publisher, "publish", refuse_past_due)
    await payment_outbox_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    stored = await _fetch_webhook_event(event_id)
    assert stored.processing_status == ProcessingStatus.PENDING
    assert stored.publish_attempts == 1 and stored.next_retry_at is not None
    async with database.session_scope() as session:
        refreshed = await SubscriptionRepository(session).get_by_id(subscription.id)
        assert refreshed.status == SubscriptionStatus.PAST_DUE
        assert refreshed.grace_until is not None
    ours = [e.event_name for e in received if getattr(e, "subscription_id", None) == str(subscription.id)]
    assert ours == ["entitlement.changed"]
    await observer.close()


@pytest.mark.asyncio
async def test_handler_exception_schedules_retry_with_backoff():
    """`subscription.charged` referencing a provider_subscription_id we
    don't recognize at all is a genuine processing failure — not a guarded
    no-op — and must go through the normal retry/backoff path."""
    event_id = await _create_committed_webhook_event(
        event_type="subscription.charged",
        payload={
            "event": "subscription.charged",
            "payload": {
                "subscription": {"entity": {"id": "sub_never_existed"}},
                "payment": {"entity": {"id": "pay_x", "amount": 100}},
            },
        },
    )

    processed = await payment_outbox_worker.run_once(settings=get_settings())
    assert processed >= 1

    stored = await _fetch_webhook_event(event_id)
    assert stored.processing_status == ProcessingStatus.PENDING
    assert stored.publish_attempts == 1
    assert stored.next_retry_at is not None
    assert stored.last_error is not None


@pytest.mark.asyncio
async def test_exhausted_retries_marks_webhook_event_failed():
    settings = get_settings().model_copy(update={"outbox_max_publish_attempts": 2})
    event_id = await _create_committed_webhook_event(
        event_type="subscription.charged",
        payload={
            "event": "subscription.charged",
            "payload": {"subscription": {"entity": {"id": "sub_never_existed_2"}}, "payment": {"entity": {"id": "pay_y", "amount": 100}}},
        },
    )

    await payment_outbox_worker.run_once(settings=settings)
    stored = await _fetch_webhook_event(event_id)
    assert stored.processing_status == ProcessingStatus.PENDING

    async with database.session_scope() as session:
        repo = WebhookEventRepository(session)
        event_in_session = await repo.get_by_payload_fingerprint(stored.payload_fingerprint)
        event_in_session.next_retry_at = None

    await payment_outbox_worker.run_once(settings=settings)
    stored = await _fetch_webhook_event(event_id)
    assert stored.processing_status == ProcessingStatus.FAILED
    assert stored.publish_attempts == 2
