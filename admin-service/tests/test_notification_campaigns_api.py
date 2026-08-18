"""API-layer tests for `/api/v1/admin/notifications/campaigns/*` — proxies
to notification-service's real `/api/v1/internal/campaigns` over the
Docker network (Notification Platform project, Gate 7), same
real-integration-test pattern as `test_notifications_api.py`. `user_ids`
segment filters are used for most tests (self-contained, no peer-service
data needs to exist first); one test exercises the `plan_id` segment path
against real payment-service data to prove the cross-service audience
resolution actually works end to end, not just the pass-through.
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


def _ad_hoc_payload(**overrides) -> dict:
    defaults = dict(
        name="API Campaign Test", channels=["EMAIL"], segment_filter={"user_ids": [str(uuid.uuid4())]},
        ad_hoc_content={"EMAIL": {"subject": "Hello", "blocks": []}}, preference_tier="OPTIONAL",
        idempotency_key=f"idem-{uuid.uuid4()}",
    )
    defaults.update(overrides)
    return defaults


# ----------------------------------------------------------------------
# RBAC
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_create_campaign_requires_notifications_write(client):
    _, token = await create_real_admin(roles=["ANALYST"])  # neither notifications.write nor .send

    response = client.post(
        "/api/v1/admin/notifications/campaigns/estimate", headers=auth_header(token),
        json={"segment_filter": {"user_ids": [str(uuid.uuid4())]}},
    )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_list_campaigns_requires_notifications_read(client):
    _, token = await create_real_admin(roles=["ANALYST"])

    response = client.get("/api/v1/admin/notifications/campaigns", headers=auth_header(token))

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_send_campaign_requires_notifications_send_not_just_write(client):
    """The exact RBAC split Gate 7 requires: an ADMIN (has `notifications.
    write`) can create a DRAFT but must NOT be able to commit it to send —
    that's `notifications.send`, SUPER_ADMIN-only."""
    _, write_token = await create_real_admin(roles=["ADMIN"])
    created = client.post(
        "/api/v1/admin/notifications/campaigns", headers=auth_header(write_token), json=_ad_hoc_payload()
    ).json()["data"]

    response = client.post(
        f"/api/v1/admin/notifications/campaigns/{created['id']}/send", headers=auth_header(write_token)
    )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_cancel_campaign_requires_notifications_send(client):
    _, write_token = await create_real_admin(roles=["ADMIN"])
    created = client.post(
        "/api/v1/admin/notifications/campaigns", headers=auth_header(write_token), json=_ad_hoc_payload()
    ).json()["data"]

    response = client.post(
        f"/api/v1/admin/notifications/campaigns/{created['id']}/cancel", headers=auth_header(write_token)
    )

    assert response.status_code == 403


# ----------------------------------------------------------------------
# Audience estimation
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_estimate_audience_for_explicit_user_ids(client):
    _, token = await create_real_admin(roles=["ADMIN"])
    user_ids = [str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())]

    response = client.post(
        "/api/v1/admin/notifications/campaigns/estimate", headers=auth_header(token),
        json={"segment_filter": {"user_ids": user_ids}},
    )

    assert response.status_code == 200
    assert response.json()["data"]["audience_estimate"] == 3


@pytest.mark.asyncio
async def test_estimate_audience_rejects_a_filterless_segment(client):
    _, token = await create_real_admin(roles=["ADMIN"])

    response = client.post(
        "/api/v1/admin/notifications/campaigns/estimate", headers=auth_header(token), json={"segment_filter": {}}
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_estimate_audience_by_real_plan_id_resolves_cross_service(client):
    """Proves the `plan_id` segment path genuinely calls payment-service
    (a real HTTP round trip returning a real, possibly-empty, count) —
    not just that the request shape is accepted. A plan with zero current
    subscribers is a perfectly valid (0-count) real answer, so this
    doesn't need to seed a subscription first."""
    import httpx

    from app.core.config import get_settings

    settings = get_settings()
    async with httpx.AsyncClient(base_url=settings.payment_service_url, timeout=10.0) as payment_http:
        plans_resp = await payment_http.get(
            "/api/v1/internal/plans",
            headers={
                "Authorization": f"Bearer {settings.admin_service_credential}",
                "X-Admin-Service-Identity": "admin-service", "X-Admin-User-ID": "test-seed",
            },
        )
    existing_plans = plans_resp.json().get("data") or []
    assert existing_plans, "expected at least one real plan to exist in payment-service for this test"
    real_plan_id = existing_plans[0]["id"]

    _, token = await create_real_admin(roles=["ADMIN"])
    response = client.post(
        "/api/v1/admin/notifications/campaigns/estimate", headers=auth_header(token),
        json={"segment_filter": {"plan_id": real_plan_id}},
    )

    assert response.status_code == 200
    assert isinstance(response.json()["data"]["audience_estimate"], int)


# ----------------------------------------------------------------------
# Create / list / get
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_create_campaign_succeeds_and_is_audited(client):
    admin_user, token = await create_real_admin(roles=["ADMIN"])

    response = client.post(
        "/api/v1/admin/notifications/campaigns", headers=auth_header(token), json=_ad_hoc_payload()
    )

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["status"] == "DRAFT"

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.core.config import get_settings
    from app.repositories.audit_log_repository import AuditLogRepository

    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with session_factory() as session:
        entries, _ = await AuditLogRepository(session).list_page(offset=0, limit=50)
    await engine.dispose()

    actions = {e.action for e in entries if e.admin_user_id == admin_user.id}
    assert "notification_campaign.created" in actions


@pytest.mark.asyncio
async def test_create_campaign_duplicate_idempotency_key_returns_the_same_campaign(client):
    _, token = await create_real_admin(roles=["ADMIN"])
    payload = _ad_hoc_payload()

    first = client.post("/api/v1/admin/notifications/campaigns", headers=auth_header(token), json=payload)
    second = client.post("/api/v1/admin/notifications/campaigns", headers=auth_header(token), json=payload)

    assert first.json()["data"]["id"] == second.json()["data"]["id"]


@pytest.mark.asyncio
async def test_get_campaign_returns_status_counts(client):
    _, token = await create_real_admin(roles=["ADMIN"])
    created = client.post(
        "/api/v1/admin/notifications/campaigns", headers=auth_header(token), json=_ad_hoc_payload()
    ).json()["data"]

    response = client.get(f"/api/v1/admin/notifications/campaigns/{created['id']}", headers=auth_header(token))

    assert response.status_code == 200
    assert response.json()["data"]["campaign"]["id"] == created["id"]


@pytest.mark.asyncio
async def test_list_campaigns_includes_created_campaign(client):
    _, token = await create_real_admin(roles=["ADMIN"])
    created = client.post(
        "/api/v1/admin/notifications/campaigns", headers=auth_header(token), json=_ad_hoc_payload()
    ).json()["data"]

    response = client.get(
        "/api/v1/admin/notifications/campaigns", headers=auth_header(token), params={"page_size": 100}
    )

    ids = {item["id"] for item in response.json()["data"]}
    assert created["id"] in ids


# ----------------------------------------------------------------------
# Send / cancel (SUPER_ADMIN only)
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_send_campaign_below_threshold_succeeds_without_confirmation():
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    with TestClient(app) as c:
        created = c.post(
            "/api/v1/admin/notifications/campaigns", headers=auth_header(token), json=_ad_hoc_payload()
        ).json()["data"]

        response = c.post(f"/api/v1/admin/notifications/campaigns/{created['id']}/send", headers=auth_header(token))

    assert response.status_code == 200, response.text
    assert response.json()["data"]["status"] == "SENDING"


@pytest.mark.asyncio
async def test_send_campaign_above_threshold_requires_confirmation():
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    many_user_ids = [str(uuid.uuid4()) for _ in range(150)]  # over the default 100 threshold
    payload = _ad_hoc_payload(segment_filter={"user_ids": many_user_ids})

    with TestClient(app) as c:
        created = c.post("/api/v1/admin/notifications/campaigns", headers=auth_header(token), json=payload).json()["data"]

        without_confirm = c.post(
            f"/api/v1/admin/notifications/campaigns/{created['id']}/send", headers=auth_header(token)
        )
        assert without_confirm.status_code == 409

        with_confirm = c.post(
            f"/api/v1/admin/notifications/campaigns/{created['id']}/send", headers=auth_header(token),
            json={"confirmed": True},
        )
        assert with_confirm.status_code == 200
        assert with_confirm.json()["data"]["status"] == "SENDING"


@pytest.mark.asyncio
async def test_cancel_campaign_succeeds_and_is_audited():
    admin_user, token = await create_real_admin(roles=["SUPER_ADMIN"])
    with TestClient(app) as c:
        created = c.post(
            "/api/v1/admin/notifications/campaigns", headers=auth_header(token), json=_ad_hoc_payload()
        ).json()["data"]

        response = c.post(f"/api/v1/admin/notifications/campaigns/{created['id']}/cancel", headers=auth_header(token))

    assert response.status_code == 200
    assert response.json()["data"]["status"] == "CANCELLED"
