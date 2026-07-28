"""API-layer tests for `/api/v1/payments/*`."""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.enums import BillingInterval
from app.models.payment import Payment
from app.models.plan import Plan
from app.repositories.payment_repository import PaymentRepository
from app.repositories.plan_repository import PlanRepository
from sendlo_shared.security import create_access_token


def _auth_header(user_id: uuid.UUID) -> dict[str, str]:
    settings = get_settings()
    token = create_access_token(
        subject=str(user_id), secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()), issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


async def _make_committed_payment(*, user_id: uuid.UUID) -> Payment:
    async with database.session_scope() as session:
        plan = await PlanRepository(session).create(
            Plan(slug=f"pay-api-{uuid.uuid4().hex[:8]}", name="Plan", amount=100, currency="INR", billing_interval=BillingInterval.ONE_TIME)
        )
        payment = await PaymentRepository(session).create(Payment(user_id=user_id, plan_id=plan.id, amount=100, currency="INR"))
    await database.dispose()
    return payment


def test_list_payments_requires_authentication(client):
    response = client.get("/api/v1/payments")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_list_payments_only_returns_own_payments(client):
    user_id = uuid.uuid4()
    payment = await _make_committed_payment(user_id=user_id)
    await _make_committed_payment(user_id=uuid.uuid4())  # someone else's

    response = client.get("/api/v1/payments", headers=_auth_header(user_id))

    assert response.status_code == 200
    ids = {p["id"] for p in response.json()["data"]}
    assert ids == {str(payment.id)}


@pytest.mark.asyncio
async def test_get_payment_ownership_check_returns_404(client):
    payment = await _make_committed_payment(user_id=uuid.uuid4())

    response = client.get(f"/api/v1/payments/{payment.id}", headers=_auth_header(uuid.uuid4()))
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_get_own_payment_returns_200(client):
    user_id = uuid.uuid4()
    payment = await _make_committed_payment(user_id=user_id)

    response = client.get(f"/api/v1/payments/{payment.id}", headers=_auth_header(user_id))
    assert response.status_code == 200
    assert response.json()["data"]["id"] == str(payment.id)
