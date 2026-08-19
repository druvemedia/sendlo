"""API-layer tests for `/api/v1/internal/deliveries/*` (plan §6a). These
commit real rows to the shared dev DB via `database.session_scope()`
(same convention as this codebase's other API-level tests, e.g.
payment-service's) — each test deletes its own row afterward so a leftover
`PENDING` EMAIL delivery never pollutes `test_delivery_dispatch_service.py`'s
exact-count assertions against the same table.
"""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.enums import Channel, DeliveryStatus
from app.models.notification_campaign import NotificationCampaign
from app.models.notification_delivery import NotificationDelivery
from app.repositories.notification_campaign_repository import NotificationCampaignRepository
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository

settings = get_settings()


async def _delete_delivery(delivery_id: str) -> None:
    async with database.session_scope() as session:
        await session.execute(delete(NotificationDelivery).where(NotificationDelivery.id == delivery_id))
    await database.dispose()


def _admin_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": str(uuid.uuid4()),
    }


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_list_deliveries_requires_service_credential(client):
    response = client.get("/api/v1/internal/deliveries")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_get_and_retry_a_failed_delivery():
    """A fresh `TestClient` is opened AFTER the async DB setup completes
    (rather than reusing the `client` fixture across the async gap, which
    hits a cross-event-loop asyncpg pool conflict — same fix already
    applied to payment-service's equivalent tests in this codebase)."""
    async with database.session_scope() as session:
        delivery = await NotificationDeliveryRepository(session).create_if_not_duplicate(
            NotificationDelivery(
                notification_key="api-test-delivery", channel=Channel.EMAIL, recipient_user_id=uuid.uuid4(),
                triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.FAILED, attempts=3,
                last_error="boom",
            )
        )
        delivery_id = str(delivery.id)
    await database.dispose()

    headers = _admin_headers()
    with TestClient(app) as c:
        get_resp = c.get(f"/api/v1/internal/deliveries/{delivery_id}", headers=headers)
        assert get_resp.status_code == 200
        assert get_resp.json()["data"]["status"] == "FAILED"

        retry_resp = c.post(f"/api/v1/internal/deliveries/{delivery_id}/retry", headers=headers)
        assert retry_resp.status_code == 200
        assert retry_resp.json()["data"]["status"] == "PENDING"
        assert retry_resp.json()["data"]["attempts"] == 0

    await _delete_delivery(delivery_id)


async def _delete_campaign(campaign_id) -> None:
    async with database.session_scope() as session:
        await session.execute(delete(NotificationCampaign).where(NotificationCampaign.id == campaign_id))
    await database.dispose()


@pytest.mark.asyncio
async def test_list_deliveries_filters_by_campaign_id():
    """Gate 8 — "campaign recipient information" is this same delivery-
    history list scoped to one campaign, no separate endpoint. `campaign_id`
    is a real FK, so both campaigns must actually exist."""
    async with database.session_scope() as session:
        campaign_repo = NotificationCampaignRepository(session)
        campaign = await campaign_repo.create(
            NotificationCampaign(
                name="Gate 8 delivery-filter test", created_by=uuid.uuid4(), channels=["EMAIL"],
                segment_filter={}, idempotency_key=f"gate8-idem-{uuid.uuid4()}",
            )
        )
        other_campaign = await campaign_repo.create(
            NotificationCampaign(
                name="Gate 8 delivery-filter test (other)", created_by=uuid.uuid4(), channels=["EMAIL"],
                segment_filter={}, idempotency_key=f"gate8-idem-{uuid.uuid4()}",
            )
        )
        campaign_id, other_campaign_id = campaign.id, other_campaign.id

        repo = NotificationDeliveryRepository(session)
        in_campaign = await repo.create_if_not_duplicate(
            NotificationDelivery(
                notification_key="api-test-campaign-scoped", channel=Channel.EMAIL, recipient_user_id=uuid.uuid4(),
                campaign_id=campaign_id, status=DeliveryStatus.SENT,
            )
        )
        other = await repo.create_if_not_duplicate(
            NotificationDelivery(
                notification_key="api-test-campaign-scoped", channel=Channel.EMAIL, recipient_user_id=uuid.uuid4(),
                campaign_id=other_campaign_id, status=DeliveryStatus.SENT,
            )
        )
        in_campaign_id, other_id = str(in_campaign.id), str(other.id)
    await database.dispose()

    with TestClient(app) as c:
        response = c.get(
            "/api/v1/internal/deliveries", headers=_admin_headers(),
            params={"campaign_id": str(campaign_id), "page_size": 100},
        )

    assert response.status_code == 200
    ids = {item["id"] for item in response.json()["data"]}
    assert in_campaign_id in ids
    assert other_id not in ids

    await _delete_delivery(in_campaign_id)
    await _delete_delivery(other_id)
    await _delete_campaign(campaign_id)
    await _delete_campaign(other_campaign_id)


@pytest.mark.asyncio
async def test_retry_a_sent_delivery_returns_409():
    async with database.session_scope() as session:
        delivery = await NotificationDeliveryRepository(session).create_if_not_duplicate(
            NotificationDelivery(
                notification_key="api-test-sent", channel=Channel.EMAIL, recipient_user_id=uuid.uuid4(),
                triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.SENT,
            )
        )
        delivery_id = str(delivery.id)
    await database.dispose()

    with TestClient(app) as c:
        response = c.post(f"/api/v1/internal/deliveries/{delivery_id}/retry", headers=_admin_headers())
        assert response.status_code == 409

    await _delete_delivery(delivery_id)
