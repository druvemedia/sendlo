"""Sendlo V1.1.3 — Razorpay AUTO cancellation for account deletion
(`SubscriptionService.cancel_for_account_deletion`) and its two internal
routes. Real Postgres (`db_session`), real `RazorpayProvider`, Razorpay's
HTTP API faked with `respx` — same tiering as `test_subscription_service.py`.

Proves: provider status is checked first; cancellation is VERIFIED; a
timeout / ambiguous response is resolved by re-reading the provider and
never reported as success when unconfirmed; payments are never touched;
the renewal-protection phase only acts on charges due inside the window;
repeat calls are no-ops.
"""

import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings
from app.models.enums import BillingInterval, PaymentStatus, RenewalMode, SubscriptionStatus
from app.models.payment import Payment
from app.models.plan import Plan
from app.models.subscription import Subscription
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.services.razorpay_provider import RazorpayProvider
from app.services.subscription_service import SubscriptionService
from sendlo_shared.exceptions import ExternalServiceException
from tests.fake_event_publisher import FakeEventPublisher

BASE_URL = "https://api.razorpay.com/v1"


def _settings() -> Settings:
    return Settings(RAZORPAY_KEY_ID="k", RAZORPAY_KEY_SECRET="s", RAZORPAY_BASE_URL=BASE_URL, SUBSCRIPTION_TOTAL_COUNT=1200)


def _service(db_session, publisher=None) -> SubscriptionService:
    settings = _settings()
    return SubscriptionService(
        plan_repo=PlanRepository(db_session),
        subscription_repo=SubscriptionRepository(db_session),
        audit_log_repo=AuditLogRepository(db_session),
        razorpay=RazorpayProvider(settings),
        event_publisher=publisher or FakeEventPublisher(),
        settings=settings,
    )


async def _plan(db_session) -> Plan:
    return await PlanRepository(db_session).create(
        Plan(slug=f"del-{uuid.uuid4().hex[:10]}", name="Pro", amount=10000, currency="INR",
             billing_interval=BillingInterval.MONTHLY, trial_days=0)
    )


async def _sub(db_session, *, user_id, plan, status=SubscriptionStatus.ACTIVE, mode=RenewalMode.AUTO,
               period_end_in=timedelta(days=20), provider_id: str | None = "auto"):
    sub = Subscription(
        user_id=user_id, plan_id=plan.id, status=status, renewal_mode=mode,
        provider_subscription_id=(f"sub_{uuid.uuid4().hex[:12]}" if provider_id == "auto" else provider_id),
        current_period_start=datetime.now(timezone.utc) - timedelta(days=10),
        current_period_end=datetime.now(timezone.utc) + period_end_in,
    )
    db_session.add(sub)
    await db_session.flush()
    return sub


def _fetch(sub, status):
    return respx.get(f"{BASE_URL}/subscriptions/{sub.provider_subscription_id}").mock(
        return_value=httpx.Response(200, json={"id": sub.provider_subscription_id, "status": status})
    )


def _cancel(sub, **kwargs):
    return respx.post(f"{BASE_URL}/subscriptions/{sub.provider_subscription_id}/cancel").mock(**kwargs)


# ---------------------------------------------------------------------------
# Deletion phase
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@respx.mock
async def test_active_mandate_is_cancelled_verified_and_payments_untouched(db_session):
    user_id, plan = uuid.uuid4(), await _plan(db_session)
    sub = await _sub(db_session, user_id=user_id, plan=plan)
    payment = Payment(user_id=user_id, plan_id=plan.id, subscription_id=sub.id, amount=10000, currency="INR",
                      provider_payment_id=f"pay_{uuid.uuid4().hex[:10]}", status=PaymentStatus.CAPTURED)
    db_session.add(payment)
    await db_session.flush()
    _fetch(sub, "active")
    cancel = _cancel(sub, return_value=httpx.Response(200, json={"status": "cancelled"}))
    publisher = FakeEventPublisher()

    result = await _service(db_session, publisher).cancel_for_account_deletion(user_id=user_id, phase="deletion")

    assert result["cancelled"] == 1 and cancel.called
    assert cancel.calls.last.request.content == b'{"cancel_at_cycle_end":0}'  # immediate, never at cycle end
    assert sub.status == SubscriptionStatus.CANCELLED
    assert any(type(e).__name__ == "SubscriptionCancelledEvent" for e in publisher.published)
    assert (await db_session.get(Payment, payment.id)) is not None  # financial record kept


@pytest.mark.asyncio
@respx.mock
async def test_timeout_then_provider_shows_cancelled_is_success(db_session):
    user_id, plan = uuid.uuid4(), await _plan(db_session)
    sub = await _sub(db_session, user_id=user_id, plan=plan)
    route = respx.get(f"{BASE_URL}/subscriptions/{sub.provider_subscription_id}").mock(
        side_effect=[httpx.Response(200, json={"status": "active"}), httpx.Response(200, json={"status": "cancelled"})]
    )
    _cancel(sub, side_effect=httpx.ReadTimeout("timed out"))

    result = await _service(db_session).cancel_for_account_deletion(user_id=user_id, phase="deletion")

    assert result["cancelled"] == 1 and route.call_count == 2  # ambiguity resolved by re-reading
    assert sub.status == SubscriptionStatus.CANCELLED


@pytest.mark.asyncio
@respx.mock
async def test_unconfirmed_cancellation_raises_and_changes_nothing_locally(db_session):
    user_id, plan = uuid.uuid4(), await _plan(db_session)
    sub = await _sub(db_session, user_id=user_id, plan=plan)
    _fetch(sub, "active")  # stays active
    _cancel(sub, side_effect=httpx.ReadTimeout("timed out"))
    with pytest.raises(ExternalServiceException):
        await _service(db_session).cancel_for_account_deletion(user_id=user_id, phase="deletion")
    assert sub.status == SubscriptionStatus.ACTIVE  # never reported/recorded as cancelled


@pytest.mark.asyncio
@respx.mock
async def test_ambiguous_cancel_response_without_provider_confirmation_raises(db_session):
    user_id, plan = uuid.uuid4(), await _plan(db_session)
    sub = await _sub(db_session, user_id=user_id, plan=plan)
    _fetch(sub, "active")
    _cancel(sub, return_value=httpx.Response(200, json={"status": "active"}))  # "OK" but not ended
    with pytest.raises(ExternalServiceException):
        await _service(db_session).cancel_for_account_deletion(user_id=user_id, phase="deletion")


@pytest.mark.asyncio
@respx.mock
async def test_provider_down_on_status_read_raises(db_session):
    user_id, plan = uuid.uuid4(), await _plan(db_session)
    sub = await _sub(db_session, user_id=user_id, plan=plan)
    respx.get(f"{BASE_URL}/subscriptions/{sub.provider_subscription_id}").mock(return_value=httpx.Response(503))
    cancel = _cancel(sub, return_value=httpx.Response(200, json={"status": "cancelled"}))
    with pytest.raises(ExternalServiceException):
        await _service(db_session).cancel_for_account_deletion(user_id=user_id, phase="deletion")
    assert not cancel.called


@pytest.mark.asyncio
@respx.mock
async def test_already_ended_at_provider_is_recorded_without_cancel_and_repeat_is_noop(db_session):
    user_id, plan = uuid.uuid4(), await _plan(db_session)
    sub = await _sub(db_session, user_id=user_id, plan=plan)  # missed webhook: locally still ACTIVE
    _fetch(sub, "completed")
    cancel = _cancel(sub, return_value=httpx.Response(200, json={"status": "cancelled"}))
    service = _service(db_session)

    first = await service.cancel_for_account_deletion(user_id=user_id, phase="deletion")
    second = await service.cancel_for_account_deletion(user_id=user_id, phase="deletion")

    assert first["already_ended"] == 1 and not cancel.called
    assert sub.status == SubscriptionStatus.CANCELLED
    assert second == {"provider_subscriptions_found": 1, "cancelled": 0, "already_ended": 1, "skipped_not_due": 0}


@pytest.mark.asyncio
@respx.mock
async def test_manual_subscriptions_are_not_touched(db_session):
    user_id, plan = uuid.uuid4(), await _plan(db_session)
    manual = await _sub(db_session, user_id=user_id, plan=plan, mode=RenewalMode.MANUAL, provider_id=None)
    result = await _service(db_session).cancel_for_account_deletion(user_id=user_id, phase="deletion")
    assert result["provider_subscriptions_found"] == 0 and manual.status == SubscriptionStatus.ACTIVE


# ---------------------------------------------------------------------------
# Renewal-protection phase (§4.5, before DELETING)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@respx.mock
async def test_renewal_protection_only_cancels_charges_due_inside_the_window(db_session):
    # One non-terminal subscription per user (ux_subscriptions_user_active):
    # one user renews inside the window, another after it.
    plan = await _plan(db_session)
    soon_user, later_user = uuid.uuid4(), uuid.uuid4()
    soon = await _sub(db_session, user_id=soon_user, plan=plan, period_end_in=timedelta(days=5))
    later = await _sub(db_session, user_id=later_user, plan=plan, period_end_in=timedelta(days=40),
                       status=SubscriptionStatus.PAST_DUE)
    _fetch(soon, "active")
    _cancel(soon, return_value=httpx.Response(200, json={"status": "cancelled"}))
    later_fetch = _fetch(later, "active")
    later_cancel = _cancel(later, return_value=httpx.Response(200, json={"status": "cancelled"}))
    renewal_before = datetime.now(timezone.utc) + timedelta(days=15)
    service = _service(db_session)

    soon_result = await service.cancel_for_account_deletion(
        user_id=soon_user, phase="renewal_protection", renewal_before=renewal_before
    )
    later_result = await service.cancel_for_account_deletion(
        user_id=later_user, phase="renewal_protection", renewal_before=renewal_before
    )

    assert soon_result["cancelled"] == 1 and soon.status == SubscriptionStatus.CANCELLED
    assert later_result["skipped_not_due"] == 1 and later_result["cancelled"] == 0
    assert later.status == SubscriptionStatus.PAST_DUE
    assert not later_cancel.called and not later_fetch.called  # not even a provider call outside the window


# ---------------------------------------------------------------------------
# Routes: authorization and wiring
# ---------------------------------------------------------------------------
def _admin_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {get_settings().admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": "system:account-deletion-worker",
    }


def test_routes_require_the_admin_service_credential():
    from app.main import app

    with TestClient(app) as client:
        uid = uuid.uuid4()
        assert client.post(f"/api/v1/internal/users/{uid}/subscriptions/cancel-for-deletion").status_code == 401
        assert client.post(
            f"/api/v1/internal/users/{uid}/subscriptions/renewal-protection",
            json={"renewal_before": datetime.now(timezone.utc).isoformat()},
        ).status_code == 401


def test_routes_succeed_for_a_user_without_subscriptions():
    from app.main import app

    with TestClient(app) as client:
        uid = uuid.uuid4()
        r = client.post(f"/api/v1/internal/users/{uid}/subscriptions/cancel-for-deletion", headers=_admin_headers())
        assert r.status_code == 200 and r.json()["data"]["provider_subscriptions_found"] == 0
        r = client.post(
            f"/api/v1/internal/users/{uid}/subscriptions/renewal-protection",
            json={"renewal_before": datetime.now(timezone.utc).isoformat()}, headers=_admin_headers(),
        )
        assert r.status_code == 200
        bad = client.post(
            f"/api/v1/internal/users/{uid}/subscriptions/renewal-protection",
            json={"renewal_before": "soon", "extra": 1}, headers=_admin_headers(),
        )
        assert bad.status_code == 422
