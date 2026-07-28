"""API-layer tests for `/api/v1/plans/*`. JWTs are minted directly with
`sendlo_shared.security` using payment-service's own configured secret/
issuer/audience — same convention as `automation-service/tests/test_automation_api.py`.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.enums import BillingInterval
from app.models.plan import Plan
from app.repositories.plan_repository import PlanRepository
from sendlo_shared.security import create_access_token


def _auth_header(user_id: uuid.UUID | None = None) -> dict[str, str]:
    settings = get_settings()
    user_id = user_id or uuid.uuid4()
    token = create_access_token(
        subject=str(user_id), secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()), issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_list_plans_requires_authentication(client):
    response = client.get("/api/v1/plans")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_list_plans_returns_active_plans(client):
    # Seeded via a real committed write (not the `db_session` rollback
    # fixture) — the API route reads through its own DB connection via
    # `get_db`, which wouldn't see an uncommitted savepoint.
    async with database.session_scope() as session:
        plan = await PlanRepository(session).create(
            Plan(slug=f"api-{uuid.uuid4().hex[:8]}", name="API Plan", amount=100, currency="INR", billing_interval=BillingInterval.ONE_TIME)
        )
    await database.dispose()

    response = client.get("/api/v1/plans", headers=_auth_header())
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    slugs = {p["slug"] for p in body["data"]}
    assert plan.slug in slugs


def test_get_unknown_plan_returns_404(client):
    response = client.get(f"/api/v1/plans/{uuid.uuid4()}", headers=_auth_header())
    assert response.status_code == 404
    assert response.json()["success"] is False
