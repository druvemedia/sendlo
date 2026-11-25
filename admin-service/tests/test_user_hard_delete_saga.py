"""API tests for `POST /admin/users/{id}/hard-delete` and the operation
endpoints (H1, 2026-11-24).

Before H1 this file drove the real saga against the running peer-service
containers. It now substitutes fake purge calls through FastAPI dependency
overrides (`get_admin_deletion_purge_clients`, `get_auth_service_client`), so
no test mutates shared development data or makes a real service request.
What the endpoints add on top of `UserDeletionService` — RBAC, the
open-request guard, the 202 shape, the retry endpoint — is exercised for
real; the saga's own state machine is covered by
`test_user_deletion_service.py`.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_admin_deletion_purge_clients, get_auth_service_client, get_restriction_guard
from app.main import app
from app.services.account_deletion_worker_service import FINAL_STEP
from app.services.deletion_plan import (
    ADMIN_LOCK_STEP,
    ADMIN_PROPAGATION_STEP,
    ADMIN_STEP_PLAN,
    RestrictionEnforcementInactiveException,
    RestrictionEnforcementUnavailableException,
)
from sendlo_shared.exceptions import ExternalServiceException
from tests._helpers import auth_header, create_real_admin


class _FakeAuthClient:
    def __init__(self, open_request: dict | None = None) -> None:
        self.open_request = open_request

    async def get_open_deletion_request_for_user(self, *, admin_user_id: str, action_id: str, user_id: str):
        return self.open_request


class _Guard:
    """Stands in for `RestrictionGuard` (its own behaviour is tested in `test_user_deletion_service.py`)."""

    def __init__(self, order: list[str]) -> None:
        self.order = order
        self.preflight_exc: Exception | None = None

    async def preflight(self, *, admin_user_id: str, action_id: str) -> dict:
        if self.preflight_exc is not None:
            raise self.preflight_exc
        return {}

    async def propagate(self, **kwargs) -> dict:
        self.order.append(ADMIN_PROPAGATION_STEP)
        return {"identity_present": True}


class _Plan:
    def __init__(self, failing: set[str] | None = None) -> None:
        self.failing = set(failing or ())
        self.order: list[str] = []
        self.guard = _Guard(self.order)

    def clients(self) -> dict:
        def make(name: str):
            async def call(*, admin_user_id: str, action_id: str, user_id: str) -> dict:
                self.order.append(name)
                if name in self.failing:
                    raise ExternalServiceException(f"simulated {name} failure")
                return {"data": {"step": name}}
            return call
        return {name: make(name) for name in ADMIN_STEP_PLAN if name != ADMIN_PROPAGATION_STEP}


@pytest.fixture
def plan():
    return _Plan()


@pytest.fixture
def auth_client():
    return _FakeAuthClient()


@pytest.fixture
def client(plan, auth_client):
    app.dependency_overrides[get_admin_deletion_purge_clients] = plan.clients
    app.dependency_overrides[get_auth_service_client] = lambda: auth_client
    app.dependency_overrides[get_restriction_guard] = lambda: plan.guard
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.pop(get_admin_deletion_purge_clients, None)
        app.dependency_overrides.pop(get_auth_service_client, None)
        app.dependency_overrides.pop(get_restriction_guard, None)


@pytest.mark.asyncio
async def test_hard_delete_requires_users_hard_delete_permission(client, plan):
    _, token = await create_real_admin(roles=["ADMIN"])  # not SUPER_ADMIN

    response = client.post(
        f"/api/v1/admin/users/{uuid.uuid4()}/hard-delete", headers=auth_header(token), json={"reason": "test"}
    )

    assert response.status_code == 403
    assert plan.order == []


@pytest.mark.asyncio
async def test_hard_delete_requires_a_reason(client, plan):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])

    response = client.post(
        f"/api/v1/admin/users/{uuid.uuid4()}/hard-delete", headers=auth_header(token), json={"reason": ""}
    )

    assert response.status_code == 422
    assert plan.order == []


@pytest.mark.asyncio
async def test_hard_delete_runs_the_full_shared_plan_and_completes(client, plan):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])

    response = client.post(
        f"/api/v1/admin/users/{uuid.uuid4()}/hard-delete", headers=auth_header(token),
        json={"reason": "H1 full plan"},
    )

    assert response.status_code == 202, response.text
    assert response.headers["Location"].startswith("/api/v1/admin/operations/")
    data = response.json()["data"]
    assert data["status"] == "COMPLETED"
    assert [s["service"] for s in data["steps"]] == ADMIN_STEP_PLAN
    assert all(s["status"] == "COMPLETED" for s in data["steps"])
    assert plan.order == ADMIN_STEP_PLAN
    by_service = {s["service"]: s for s in data["steps"]}
    assert by_service["gmb-service"]["result"] == {"step": "gmb-service"}


@pytest.mark.asyncio
async def test_a_failed_step_keeps_the_identity_and_the_retry_endpoint_completes_it(client, plan):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    plan.failing = {"gmb-service"}

    data = client.post(
        f"/api/v1/admin/users/{uuid.uuid4()}/hard-delete", headers=auth_header(token),
        json={"reason": "gmb revocation fails"},
    ).json()["data"]

    assert data["status"] == "PARTIALLY_FAILED"
    steps = {s["service"]: s for s in data["steps"]}
    assert steps["gmb-service"]["status"] == "FAILED"
    assert steps[FINAL_STEP]["status"] == "BLOCKED"
    assert steps[FINAL_STEP]["error_code"] == "PREREQUISITES_INCOMPLETE"
    assert FINAL_STEP not in plan.order

    refused = client.post(f"/api/v1/admin/operations/{data['id']}/retry", headers=auth_header(token),
                          json={"service": FINAL_STEP})
    assert refused.status_code == 409
    assert FINAL_STEP not in plan.order

    plan.failing = set()
    retried = client.post(f"/api/v1/admin/operations/{data['id']}/retry", headers=auth_header(token),
                          json={"service": "gmb-service"})
    assert retried.status_code == 200, retried.text
    after = retried.json()["data"]
    assert after["status"] == "COMPLETED"
    assert all(s["status"] == "COMPLETED" for s in after["steps"])
    assert plan.order.count(FINAL_STEP) == 1


@pytest.mark.asyncio
async def test_lock_runs_before_the_first_cleanup_call(client, plan):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    client.post(f"/api/v1/admin/users/{uuid.uuid4()}/hard-delete", headers=auth_header(token),
                json={"reason": "lock first"})
    assert plan.order[0] == ADMIN_LOCK_STEP


@pytest.mark.asyncio
async def test_an_open_self_service_request_refuses_the_hard_delete_before_any_step(client, plan, auth_client):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    auth_client.open_request = {"id": str(uuid.uuid4()), "status": "PENDING"}

    response = client.post(f"/api/v1/admin/users/{uuid.uuid4()}/hard-delete", headers=auth_header(token),
                           json={"reason": "user has a pending request"})

    assert response.status_code == 409
    assert plan.order == []


@pytest.mark.asyncio
async def test_repeated_hard_delete_of_the_same_user_is_idempotent(client, plan):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    target_user_id = uuid.uuid4()

    first = client.post(f"/api/v1/admin/users/{target_user_id}/hard-delete", headers=auth_header(token),
                        json={"reason": "idempotent saga test - first"})
    second = client.post(f"/api/v1/admin/users/{target_user_id}/hard-delete", headers=auth_header(token),
                         json={"reason": "idempotent saga test - second"})

    assert first.status_code == second.status_code == 202
    assert first.json()["data"]["status"] == second.json()["data"]["status"] == "COMPLETED"
    assert first.json()["data"]["id"] != second.json()["data"]["id"]


@pytest.mark.asyncio
async def test_get_operation_requires_users_read_permission(client):
    """Both `create_real_admin` calls happen BEFORE requests are made — interleaving async DB setup with an
    already-open TestClient hits a cross-event-loop asyncpg pool conflict."""
    _, super_token = await create_real_admin(roles=["SUPER_ADMIN"])
    _, no_read_token = await create_real_admin(roles=[])

    created = client.post(
        f"/api/v1/admin/users/{uuid.uuid4()}/hard-delete", headers=auth_header(super_token),
        json={"reason": "for get-operation RBAC test"},
    ).json()["data"]

    assert client.get(f"/api/v1/admin/operations/{created['id']}", headers=auth_header(no_read_token)).status_code == 403
    ok = client.get(f"/api/v1/admin/operations/{created['id']}", headers=auth_header(super_token))
    assert ok.status_code == 200
    assert [s["service"] for s in ok.json()["data"]["steps"]] == ADMIN_STEP_PLAN


@pytest.mark.asyncio
@pytest.mark.parametrize("exc, status", [
    (RestrictionEnforcementInactiveException("enforcement disabled in gmb-service"), 409),
    (RestrictionEnforcementUnavailableException("gmb-service unreachable"), 503),
])
async def test_the_hard_delete_refuses_to_start_without_confirmed_restriction_enforcement(client, plan, exc, status):
    """H-2: with enforcement disabled (or its setting missing) or unconfirmable in any gated service, nothing
    happens — no operation, no lock, no cleanup."""
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    plan.guard.preflight_exc = exc

    response = client.post(f"/api/v1/admin/users/{uuid.uuid4()}/hard-delete", headers=auth_header(token),
                           json={"reason": "enforcement off"})

    assert response.status_code == status, response.text
    assert response.json()["success"] is False
    assert exc.error_code in response.text
    assert plan.order == []
