"""Real cross-service integration test for `POST /admin/users/{id}/hard-
delete` (Gate 9 adds notification-service as a step; WhatsApp Core Feature
Phase 1C adds whatsapp-service) — hits the actual running admin-service ->
{automation,instagram,notification,payment,whatsapp,auth}-service
containers over the Docker network, same real-integration-test pattern as
`test_notification_campaigns_api.py`.

Uses a synthetic (never-registered) `user_id` rather than a real auth-
service signup: every purge endpoint in this saga is independently
confirmed idempotent/safe-no-op for a user with nothing to delete (each
service's own `admin_purge_service`/equivalent docstring states this), so
a synthetic id genuinely exercises the full real saga — real network calls,
real credential headers, real operation/step persistence — without needing
a real cross-service account first. What this test does NOT prove is "real
seeded notification data actually gets deleted" — that's covered by
notification-service's own `test_admin_purge_service.py` (full seeded-data
purge, same-user isolation, global-content retention) plus this gate's
documented manual live verification (real device tokens/preferences/
deliveries/campaign membership, hard-deleted, confirmed via API + direct
SQL) in the plan doc's Gate 9 status block.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests._helpers import auth_header, create_real_admin


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.mark.asyncio
async def test_hard_delete_requires_users_hard_delete_permission(client):
    _, token = await create_real_admin(roles=["ADMIN"])  # not SUPER_ADMIN

    response = client.post(
        f"/api/v1/admin/users/{uuid.uuid4()}/hard-delete", headers=auth_header(token), json={"reason": "test"}
    )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_hard_delete_requires_a_reason(client):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])

    response = client.post(
        f"/api/v1/admin/users/{uuid.uuid4()}/hard-delete", headers=auth_header(token), json={"reason": ""}
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_hard_delete_runs_all_six_steps_including_whatsapp_service_and_completes(client):
    """The real saga, real network calls, against a synthetic user with
    nothing anywhere to delete — every step must still genuinely execute
    and report COMPLETED, notification-service and (WhatsApp Core Feature
    Phase 1C) whatsapp-service included."""
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    target_user_id = uuid.uuid4()

    response = client.post(
        f"/api/v1/admin/users/{target_user_id}/hard-delete", headers=auth_header(token),
        json={"reason": "Gate 9 automated saga verification"},
    )

    assert response.status_code == 202, response.text
    data = response.json()["data"]
    assert data["status"] == "COMPLETED"
    steps_by_service = {s["service"]: s for s in data["steps"]}
    assert set(steps_by_service.keys()) == {
        "automation-service", "instagram-service", "notification-service", "payment-service",
        "whatsapp-service", "auth-service",
    }
    assert all(s["status"] == "COMPLETED" for s in steps_by_service.values())
    # notification-service's real purge response shape — proves the real
    # network round trip happened, not a stubbed/faked call.
    assert steps_by_service["notification-service"]["result"] == {
        "in_app_notifications_deleted": 0, "notification_deliveries_deleted": 0,
        "device_tokens_deleted": 0, "notification_preferences_deleted": 0,
        "campaigns_recipient_reference_removed": 0,
    }


@pytest.mark.asyncio
async def test_repeated_hard_delete_of_the_same_never_existed_user_is_idempotent(client):
    """Every step is independently idempotent — running the whole saga
    twice against the same (still-nonexistent) user must succeed both
    times, not error on the second run."""
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    target_user_id = uuid.uuid4()

    first = client.post(
        f"/api/v1/admin/users/{target_user_id}/hard-delete", headers=auth_header(token),
        json={"reason": "idempotent saga test - first"},
    )
    second = client.post(
        f"/api/v1/admin/users/{target_user_id}/hard-delete", headers=auth_header(token),
        json={"reason": "idempotent saga test - second"},
    )

    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json()["data"]["status"] == "COMPLETED"
    assert second.json()["data"]["status"] == "COMPLETED"
    assert first.json()["data"]["id"] != second.json()["data"]["id"]  # two distinct operations, both clean


@pytest.mark.asyncio
async def test_get_operation_requires_users_read_permission():
    """Both `create_real_admin` calls happen BEFORE the `TestClient` opens
    (same fix as `test_internal_deliveries_api.py`'s `test_get_and_retry_a_
    failed_delivery`) — interleaving async DB setup with an already-open
    TestClient hits a cross-event-loop asyncpg pool conflict."""
    _, super_token = await create_real_admin(roles=["SUPER_ADMIN"])
    _, no_read_token = await create_real_admin(roles=[])

    with TestClient(app) as c:
        created = c.post(
            f"/api/v1/admin/users/{uuid.uuid4()}/hard-delete", headers=auth_header(super_token),
            json={"reason": "for get-operation RBAC test"},
        ).json()["data"]

        response = c.get(f"/api/v1/admin/operations/{created['id']}", headers=auth_header(no_read_token))

    assert response.status_code == 403
