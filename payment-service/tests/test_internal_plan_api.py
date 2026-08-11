"""API-layer tests for `/api/v1/internal/plans/*` — admin-scoped plan
authoring, consumed only by admin-service. Authenticated with the shared
`ADMIN_SERVICE_CREDENTIAL`, not a creator JWT — see
`app/api/v1/internal_plan.py`'s module docstring.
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

settings = get_settings()


def _admin_headers(admin_user_id: str = "admin-test") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": admin_user_id,
    }


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_list_plans_requires_service_credential(client):
    response = client.get("/api/v1/internal/plans")
    assert response.status_code == 401


def test_list_plans_rejects_wrong_credential(client):
    response = client.get(
        "/api/v1/internal/plans",
        headers={
            "Authorization": "Bearer wrong-credential",
            "X-Admin-Service-Identity": "admin-service",
            "X-Admin-User-ID": "admin-test",
        },
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_list_plans_includes_inactive_plans(client):
    """Unlike creator-facing `GET /plans`, the admin listing must include
    inactive plans (so an admin can find and re-enable one)."""
    async with database.session_scope() as session:
        plan = await PlanRepository(session).create(
            Plan(
                slug=f"inactive-{uuid.uuid4().hex[:8]}", name="Inactive Plan", amount=100, currency="INR",
                billing_interval=BillingInterval.ONE_TIME, active=False,
            )
        )
    await database.dispose()

    response = client.get("/api/v1/internal/plans", headers=_admin_headers())
    assert response.status_code == 200
    slugs = {p["slug"] for p in response.json()["data"]}
    assert plan.slug in slugs


def test_create_plan(client):
    slug = f"created-{uuid.uuid4().hex[:8]}"
    response = client.post(
        "/api/v1/internal/plans",
        headers=_admin_headers(),
        json={"slug": slug, "name": "Created Plan", "amount": 999, "billing_interval": "MONTHLY"},
    )
    assert response.status_code == 200
    assert response.json()["data"]["slug"] == slug
    assert response.json()["data"]["active"] is True


def test_update_plan_rejects_unknown_field(client):
    create = client.post(
        "/api/v1/internal/plans",
        headers=_admin_headers(),
        json={"slug": f"upd-{uuid.uuid4().hex[:8]}", "name": "To Update", "amount": 100, "billing_interval": "MONTHLY"},
    )
    plan_id = create.json()["data"]["id"]

    # billing_interval isn't a field InternalPlanUpdateRequest even accepts
    # (structural identity — see the schema's docstring), so this is a 422
    # from Pydantic itself, not a 400 from AdminPlanService.
    response = client.patch(
        f"/api/v1/internal/plans/{plan_id}", headers=_admin_headers(), json={"billing_interval": "YEARLY"}
    )
    assert response.status_code == 422


def test_update_plan_amount(client):
    create = client.post(
        "/api/v1/internal/plans",
        headers=_admin_headers(),
        json={"slug": f"reprice-{uuid.uuid4().hex[:8]}", "name": "Repriceable", "amount": 100, "billing_interval": "MONTHLY"},
    )
    plan_id = create.json()["data"]["id"]

    response = client.patch(f"/api/v1/internal/plans/{plan_id}", headers=_admin_headers(), json={"amount": 500})
    assert response.status_code == 200
    assert response.json()["data"]["amount"] == 500
