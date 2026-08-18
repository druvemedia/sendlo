"""API-layer tests for `/api/v1/notifications/*` — creator-facing, JWT-
authenticated (plan §6b, Gate 3). JWTs are minted directly with
`sendlo_shared.security` using notification-service's own configured
secret/issuer/audience, same pattern as usage-service's
`test_usage_api.py`.

`InAppNotification.delivery_id` is a real FK to `notification_deliveries.
id` — every notification created here is backed by a genuine delivery row
(`_make_delivery`), not a random UUID (which would fail the FK constraint,
not raise the uniqueness conflict these tests aren't testing). These
commit to the shared dev DB via `database.session_scope()` (same
convention as this codebase's other API-level tests) and clean up their
own delivery + notification rows afterward, so they don't pollute the
dispatch worker's IN_APP sweep query for any other test/live run.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.enums import Channel, DeliveryStatus
from app.models.in_app_notification import InAppNotification
from app.models.notification_delivery import NotificationDelivery
from app.repositories.in_app_notification_repository import InAppNotificationRepository
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from sendlo_shared.security import create_access_token

settings = get_settings()


def _auth_header(user_id: uuid.UUID) -> dict[str, str]:
    token = create_access_token(
        subject=str(user_id), secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()), issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


async def _make_delivery(session, *, recipient_user_id) -> NotificationDelivery:
    return await NotificationDeliveryRepository(session).create_if_not_duplicate(
        NotificationDelivery(
            notification_key="workflow_failed", channel=Channel.IN_APP, recipient_user_id=recipient_user_id,
            triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.PENDING,
        )
    )


async def _cleanup(notification_ids: list[str], delivery_ids: list[uuid.UUID]) -> None:
    async with database.session_scope() as session:
        await session.execute(InAppNotification.__table__.delete().where(InAppNotification.id.in_(notification_ids)))
        await session.execute(NotificationDelivery.__table__.delete().where(NotificationDelivery.id.in_(delivery_ids)))
    await database.dispose()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_list_notifications_requires_authentication(client):
    assert client.get("/api/v1/notifications").status_code == 401


def test_unread_count_requires_authentication(client):
    assert client.get("/api/v1/notifications/unread-count").status_code == 401


def test_mark_read_requires_authentication(client):
    assert client.post(f"/api/v1/notifications/{uuid.uuid4()}/read").status_code == 401


def test_mark_all_read_requires_authentication(client):
    assert client.post("/api/v1/notifications/read-all").status_code == 401


def test_get_notification_requires_authentication(client):
    assert client.get(f"/api/v1/notifications/{uuid.uuid4()}").status_code == 401


@pytest.mark.asyncio
async def test_full_notification_lifecycle_via_api():
    # Explicit `created_at` timestamps: `server_default=func.now()` returns
    # the SAME value for every statement inside one transaction (Postgres's
    # `now()` is transaction-scoped), so n1/n2 would otherwise tie for
    # "newest" — same fix payment-service's own ordering tests already
    # document.
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    user_id = uuid.uuid4()
    async with database.session_scope() as session:
        d1 = await _make_delivery(session, recipient_user_id=user_id)
        d2 = await _make_delivery(session, recipient_user_id=user_id)
        repo = InAppNotificationRepository(session)
        n1 = await repo.create_if_not_duplicate(
            InAppNotification(
                user_id=user_id, notification_key="workflow_failed", delivery_id=d1.id,
                title="First", body="Body 1", created_at=now - timedelta(seconds=1),
            )
        )
        n2 = await repo.create_if_not_duplicate(
            InAppNotification(
                user_id=user_id, notification_key="workflow_failed", delivery_id=d2.id,
                title="Second", body="Body 2", created_at=now,
            )
        )
        n1_id, n2_id = str(n1.id), str(n2.id)
        d1_id, d2_id = d1.id, d2.id
    await database.dispose()

    headers = _auth_header(user_id)
    with TestClient(app) as c:
        # unread count
        count_resp = c.get("/api/v1/notifications/unread-count", headers=headers)
        assert count_resp.status_code == 200
        assert count_resp.json()["data"]["unread_count"] == 2

        # list + pagination
        list_resp = c.get("/api/v1/notifications", headers=headers, params={"page": 1, "page_size": 1})
        assert list_resp.status_code == 200
        assert list_resp.json()["metadata"]["total"] == 2
        assert len(list_resp.json()["data"]) == 1
        assert list_resp.json()["data"][0]["title"] == "Second"  # newest first

        page2_resp = c.get("/api/v1/notifications", headers=headers, params={"page": 2, "page_size": 1})
        assert page2_resp.json()["data"][0]["title"] == "First"

        # detail
        detail_resp = c.get(f"/api/v1/notifications/{n1_id}", headers=headers)
        assert detail_resp.status_code == 200
        assert detail_resp.json()["data"]["title"] == "First"
        assert detail_resp.json()["data"]["is_read"] is False  # viewing detail does NOT auto-mark-read

        # mark one read
        read_resp = c.post(f"/api/v1/notifications/{n1_id}/read", headers=headers)
        assert read_resp.status_code == 200
        assert read_resp.json()["data"]["is_read"] is True

        count_after_one_read = c.get("/api/v1/notifications/unread-count", headers=headers)
        assert count_after_one_read.json()["data"]["unread_count"] == 1

        # mark all read
        mark_all_resp = c.post("/api/v1/notifications/read-all", headers=headers)
        assert mark_all_resp.status_code == 200
        assert mark_all_resp.json()["data"]["marked_read"] == 1  # only n2 was still unread

        count_after_all_read = c.get("/api/v1/notifications/unread-count", headers=headers)
        assert count_after_all_read.json()["data"]["unread_count"] == 0

    await _cleanup([n1_id, n2_id], [d1_id, d2_id])


@pytest.mark.asyncio
async def test_user_a_cannot_access_user_bs_notification_detail():
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    async with database.session_scope() as session:
        delivery = await _make_delivery(session, recipient_user_id=user_b)
        notif = await InAppNotificationRepository(session).create_if_not_duplicate(
            InAppNotification(
                user_id=user_b, notification_key="workflow_failed", delivery_id=delivery.id, title="Secret",
                body="Body",
            )
        )
        notif_id = str(notif.id)
        delivery_id = delivery.id
    await database.dispose()

    with TestClient(app) as c:
        response = c.get(f"/api/v1/notifications/{notif_id}", headers=_auth_header(user_a))
        assert response.status_code == 404

    await _cleanup([notif_id], [delivery_id])


@pytest.mark.asyncio
async def test_user_a_cannot_mark_user_bs_notification_read():
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    async with database.session_scope() as session:
        delivery = await _make_delivery(session, recipient_user_id=user_b)
        notif = await InAppNotificationRepository(session).create_if_not_duplicate(
            InAppNotification(
                user_id=user_b, notification_key="workflow_failed", delivery_id=delivery.id, title="Secret",
                body="Body",
            )
        )
        notif_id = str(notif.id)
        delivery_id = delivery.id
    await database.dispose()

    with TestClient(app) as c:
        response = c.post(f"/api/v1/notifications/{notif_id}/read", headers=_auth_header(user_a))
        assert response.status_code == 404

    async with database.session_scope() as session:
        result = await session.get(InAppNotification, uuid.UUID(notif_id))
        assert result.is_read is False  # untouched by user A's attempt
    await database.dispose()

    await _cleanup([notif_id], [delivery_id])


@pytest.mark.asyncio
async def test_user_a_never_sees_user_bs_notifications_in_list_or_unread_count():
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    async with database.session_scope() as session:
        delivery = await _make_delivery(session, recipient_user_id=user_b)
        notif = await InAppNotificationRepository(session).create_if_not_duplicate(
            InAppNotification(
                user_id=user_b, notification_key="workflow_failed", delivery_id=delivery.id, title="B's",
                body="Body",
            )
        )
        notif_id = str(notif.id)
        delivery_id = delivery.id
    await database.dispose()

    with TestClient(app) as c:
        list_resp = c.get("/api/v1/notifications", headers=_auth_header(user_a))
        assert list_resp.json()["metadata"]["total"] == 0

        count_resp = c.get("/api/v1/notifications/unread-count", headers=_auth_header(user_a))
        assert count_resp.json()["data"]["unread_count"] == 0

    await _cleanup([notif_id], [delivery_id])


def test_get_unknown_notification_returns_404(client):
    response = client.get(f"/api/v1/notifications/{uuid.uuid4()}", headers=_auth_header(uuid.uuid4()))
    assert response.status_code == 404
