"""`BillingHealthService` — the dead-man's-switch signals `GET /billing/health`
exposes. Real Postgres (`db_session`), `respx` for the Razorpay ping.

`webhook_events` is queried table-wide (there's no per-test scoping for a
"how long has the oldest row been waiting" question) — other test files
commit real rows to it via the `database` singleton (not the `db_session`
rollback fixture), so a stray leftover PENDING/FAILED row would make a
naive "starts clean" assumption flaky. Cleaned explicitly before each test
here, same pattern `test_payment_outbox_worker.py` already uses for the
identical reason.
"""

import uuid
from datetime import timedelta

import httpx
import pytest
import pytest_asyncio
import respx
from sqlalchemy import text

from app.core.config import Settings
from app.db.session import database
from app.models.enums import BillingInterval, ProcessingStatus, RenewalMode, SubscriptionStatus
from app.models.plan import Plan
from app.models.subscription import Subscription
from app.models.webhook_event import WebhookEvent
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.repositories.webhook_event_repository import WebhookEventRepository
from app.services.billing_health_service import BillingHealthService
from app.services.razorpay_provider import RazorpayProvider
from sendlo_shared.utils import utcnow

pytestmark = pytest.mark.asyncio

BASE_URL = "https://api.razorpay.com/v1"


@pytest_asyncio.fixture(autouse=True)
async def _clean_webhook_events():
    async with database.session_scope() as session:
        await session.execute(text("DELETE FROM payment.webhook_events"))
    yield
    await database.dispose()


def _settings(**overrides) -> Settings:
    defaults = dict(
        RAZORPAY_KEY_ID="k", RAZORPAY_KEY_SECRET="s", RAZORPAY_BASE_URL=BASE_URL,
        OUTBOX_POLL_INTERVAL_SECONDS=2.0, SUBSCRIPTION_WORKER_POLL_INTERVAL_SECONDS=300.0,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _make_service(db_session, *, settings: Settings | None = None) -> BillingHealthService:
    return BillingHealthService(
        webhook_event_repo=WebhookEventRepository(db_session),
        subscription_repo=SubscriptionRepository(db_session),
        razorpay=RazorpayProvider(settings or _settings()),
        settings=settings or _settings(),
    )


@respx.mock
async def test_healthy_with_nothing_pending_or_failed(db_session):
    respx.get(f"{BASE_URL}/payments").mock(return_value=httpx.Response(200, json={"items": []}))
    service = _make_service(db_session)

    result = await service.get_health()

    assert result.outbox_worker_status == "idle"
    assert result.subscription_worker_status == "healthy"
    assert result.oldest_pending_webhook_event_seconds is None
    assert result.failed_webhook_events == 0
    assert result.razorpay_reachable is True


@respx.mock
async def test_outbox_healthy_when_pending_row_is_recent(db_session):
    respx.get(f"{BASE_URL}/payments").mock(return_value=httpx.Response(200, json={"items": []}))
    db_session.add(WebhookEvent(event_type="payment.captured", payload={}, payload_fingerprint=uuid.uuid4().hex))
    await db_session.flush()
    service = _make_service(db_session, settings=_settings(OUTBOX_POLL_INTERVAL_SECONDS=60.0))

    result = await service.get_health()

    assert result.outbox_worker_status == "healthy"
    assert result.oldest_pending_webhook_event_seconds is not None
    assert result.oldest_pending_webhook_event_seconds < 60 * 5


@respx.mock
async def test_outbox_stale_when_pending_row_is_old(db_session):
    respx.get(f"{BASE_URL}/payments").mock(return_value=httpx.Response(200, json={"items": []}))
    event = WebhookEvent(event_type="payment.captured", payload={}, payload_fingerprint=uuid.uuid4().hex)
    db_session.add(event)
    await db_session.flush()
    # Backdated far enough that no ambiguity about the stale threshold exists.
    await db_session.execute(
        text("UPDATE payment.webhook_events SET created_at = :ts WHERE id = :id"),
        {"ts": utcnow() - timedelta(days=1), "id": event.id},
    )
    # The raw UPDATE bypasses the ORM, so the already-flushed `event` object
    # in the session's identity map still holds the old `created_at` — a
    # later `SELECT` for the same row returns that same cached object rather
    # than re-reading it, unless explicitly refreshed.
    await db_session.refresh(event)
    service = _make_service(db_session, settings=_settings(OUTBOX_POLL_INTERVAL_SECONDS=2.0))  # stale after 10s

    result = await service.get_health()

    assert result.outbox_worker_status == "stale"


@respx.mock
async def test_failed_webhook_events_counted(db_session):
    respx.get(f"{BASE_URL}/payments").mock(return_value=httpx.Response(200, json={"items": []}))
    db_session.add(
        WebhookEvent(
            event_type="payment.captured", payload={}, payload_fingerprint=uuid.uuid4().hex,
            processing_status=ProcessingStatus.FAILED,
        )
    )
    await db_session.flush()
    service = _make_service(db_session)

    result = await service.get_health()

    assert result.failed_webhook_events == 1


@respx.mock
async def test_subscription_worker_stale_when_manual_active_row_is_overdue(db_session):
    respx.get(f"{BASE_URL}/payments").mock(return_value=httpx.Response(200, json={"items": []}))
    plan = await PlanRepository(db_session).create(
        Plan(slug=f"p-{uuid.uuid4().hex[:12]}", name="P", amount=100, currency="INR", billing_interval=BillingInterval.MONTHLY)
    )
    await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL,
            current_period_end=utcnow() - timedelta(hours=1),
        )
    )
    service = _make_service(db_session, settings=_settings(SUBSCRIPTION_WORKER_POLL_INTERVAL_SECONDS=1.0))  # stale after 5s

    result = await service.get_health()

    assert result.subscription_worker_status == "stale"


async def test_razorpay_unreachable_reports_false(db_session):
    with respx.mock:
        respx.get(f"{BASE_URL}/payments").mock(side_effect=httpx.ConnectTimeout("timed out"))
        service = _make_service(db_session)
        result = await service.get_health()

    assert result.razorpay_reachable is False
