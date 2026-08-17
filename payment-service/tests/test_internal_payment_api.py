"""API-layer tests for `/api/v1/internal/payments` — admin-scoped,
read-only, all-users listing consumed only by admin-service."""

import uuid
from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.enums import BillingInterval, PaymentStatus
from app.models.payment import Payment
from app.models.plan import Plan
from app.repositories.payment_repository import PaymentRepository
from app.repositories.plan_repository import PlanRepository

settings = get_settings()

# Same fixed-past-date strategy as `test_payment_repository.py` — this
# route queries the whole `payments` table with no user scope, so a date
# window nowhere near any other test's `now()`-based timestamps keeps the
# assertions exact-value against the shared dev DB.
_SUMMARY_DAY = date(2020, 7, 20)
_SUMMARY_AT = datetime(2020, 7, 20, 9, 0, 0, tzinfo=timezone.utc)


def _admin_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": "admin-test",
    }


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_list_payments_requires_service_credential(client):
    response = client.get("/api/v1/internal/payments")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_list_payments_includes_user_id_and_supports_status_filter(client):
    user_id = uuid.uuid4()
    async with database.session_scope() as session:
        plan = await PlanRepository(session).create(
            Plan(
                slug=f"pay-plan-{uuid.uuid4().hex[:8]}", name="Pay Plan", amount=100, currency="INR",
                billing_interval=BillingInterval.ONE_TIME,
            )
        )
        payment = await PaymentRepository(session).create(
            Payment(user_id=user_id, plan_id=plan.id, amount=100, currency="INR", status=PaymentStatus.CAPTURED)
        )
    await database.dispose()

    response = client.get(
        "/api/v1/internal/payments", headers=_admin_headers(), params={"status": "CAPTURED", "page_size": 100}
    )
    assert response.status_code == 200
    items = response.json()["data"]
    match = next(item for item in items if item["id"] == str(payment.id))
    assert match["user_id"] == str(user_id)
    assert match["status"] == "CAPTURED"


def test_payments_summary_requires_service_credential(client):
    response = client.get("/api/v1/internal/payments/summary")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_payments_summary_computes_gross_refund_failed_net():
    """This route commits real rows to the shared dev DB via
    `database.session_scope()` — repeated test runs against the same fixed
    `_SUMMARY_DAY` accumulate, so this asserts by delta (before/after), same
    convention as `test_subscriptions_summary_counts_by_status`. A fresh
    `TestClient` is opened separately before/after the async DB work for
    the same event-loop reason documented there."""
    params = {"period": "custom", "date_from": _SUMMARY_DAY.isoformat(), "date_to": _SUMMARY_DAY.isoformat()}
    with TestClient(app) as c:
        before = c.get("/api/v1/internal/payments/summary", headers=_admin_headers(), params=params).json()["data"]

    async with database.session_scope() as session:
        plan = await PlanRepository(session).create(
            Plan(
                slug=f"sum-plan-{uuid.uuid4().hex[:8]}", name="Summary Plan", amount=100, currency="INR",
                billing_interval=BillingInterval.ONE_TIME,
            )
        )
        repo = PaymentRepository(session)
        await repo.create(
            Payment(
                user_id=uuid.uuid4(), plan_id=plan.id, amount=1000, currency="INR",
                status=PaymentStatus.CAPTURED, captured_at=_SUMMARY_AT,
            )
        )
        refunded = await repo.create(
            Payment(
                user_id=uuid.uuid4(), plan_id=plan.id, amount=400, currency="INR",
                status=PaymentStatus.REFUNDED, captured_at=_SUMMARY_AT,
            )
        )
        refunded.refunded_amount = 400
        refunded.refunded_at = _SUMMARY_AT
        await repo.save(refunded)
        await repo.create(
            Payment(
                user_id=uuid.uuid4(), plan_id=plan.id, amount=250, currency="INR",
                status=PaymentStatus.FAILED, created_at=_SUMMARY_AT,
            )
        )
    await database.dispose()

    with TestClient(app) as c:
        after = c.get("/api/v1/internal/payments/summary", headers=_admin_headers(), params=params).json()["data"]

    assert after["currency"] == "INR"
    assert after["unit"] == "paise"
    assert after["gross_revenue"] - before["gross_revenue"] == 1400  # CAPTURED (1000) + REFUNDED (400)
    assert after["gross_revenue_count"] - before["gross_revenue_count"] == 2
    assert after["refund_amount"] - before["refund_amount"] == 400
    assert after["refund_count"] - before["refund_count"] == 1
    assert after["net_revenue"] - before["net_revenue"] == 1000  # 1400 gross - 400 refunded
    assert after["failed_attempted_amount"] - before["failed_attempted_amount"] == 250
    assert after["failed_count"] - before["failed_count"] == 1
    assert "refund_data_complete_since" in after
