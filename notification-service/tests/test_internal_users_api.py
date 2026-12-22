"""API-layer tests for `/api/v1/internal/users/{user_id}/*` (Gate 8) — admin
visibility into a user's notification preferences and device-token status.
The device-token assertion is the security-critical one: `credential` must
never appear in the response, only status fields (platform, validity,
last-used).

Also (Gate 9) `DELETE .../purge` — the notification-service step of
admin-service's cross-service user hard-delete saga."""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.device_token import DeviceToken
from app.models.enums import Platform
from app.models.notification_preference import NotificationPreference
from app.repositories.device_token_repository import DeviceTokenRepository
from app.repositories.notification_preference_repository import NotificationPreferenceRepository

settings = get_settings()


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


def test_user_visibility_routes_require_service_credential(client):
    user_id = uuid.uuid4()
    assert client.get(f"/api/v1/internal/users/{user_id}/preferences").status_code == 401
    assert client.get(f"/api/v1/internal/users/{user_id}/device-tokens").status_code == 401
    assert client.delete(f"/api/v1/internal/users/{user_id}/purge").status_code == 401


@pytest.mark.asyncio
async def test_get_user_preferences_materializes_defaults_for_a_never_seen_user():
    user_id = uuid.uuid4()

    with TestClient(app) as c:
        response = c.get(f"/api/v1/internal/users/{user_id}/preferences", headers=_admin_headers())

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["marketing_opt_in"] is False
    assert isinstance(data["optional_channels"], dict)

    async with database.session_scope() as session:
        await session.execute(NotificationPreference.__table__.delete().where(NotificationPreference.user_id == user_id))
    await database.dispose()


@pytest.mark.asyncio
async def test_list_user_device_tokens_never_exposes_credential():
    user_id = uuid.uuid4()
    async with database.session_scope() as session:
        token = await DeviceTokenRepository(session).upsert(
            user_id=user_id, platform=Platform.IOS, device_id="gate8-admin-view-device",
            credential={"device_token": "super-secret-apns-token"},
        )
        token_id = str(token.id)
    await database.dispose()

    with TestClient(app) as c:
        response = c.get(f"/api/v1/internal/users/{user_id}/device-tokens", headers=_admin_headers())

    assert response.status_code == 200
    data = response.json()["data"]
    assert any(item["id"] == token_id for item in data)
    for item in data:
        assert "credential" not in item
        assert set(item.keys()) == {
            "id", "platform", "device_id", "is_valid", "apns_environment", "app_version", "last_used_at",
            "last_seen_at", "created_at",
        }
        assert "credential" not in item and "token_hash" not in item
    assert "super-secret-apns-token" not in response.text

    async with database.session_scope() as session:
        await session.execute(DeviceToken.__table__.delete().where(DeviceToken.user_id == user_id))
    await database.dispose()


@pytest.mark.asyncio
async def test_purge_deletes_preferences_and_device_tokens_and_is_idempotent():
    """Gate 9 — the notification-service step of the hard-delete saga,
    exercised through the real route rather than the service directly."""
    user_id = uuid.uuid4()
    async with database.session_scope() as session:
        await NotificationPreferenceRepository(session).get_or_create_for_user(user_id)
        await DeviceTokenRepository(session).upsert(
            user_id=user_id, platform=Platform.IOS, device_id="gate9-purge-device",
            credential={"device_token": "irrelevant"},
        )
    await database.dispose()

    with TestClient(app) as c:
        first = c.delete(f"/api/v1/internal/users/{user_id}/purge", headers=_admin_headers())
        assert first.status_code == 200, first.text
        assert first.json()["data"]["notification_preferences_deleted"] == 1
        assert first.json()["data"]["device_tokens_deleted"] == 1

        second = c.delete(f"/api/v1/internal/users/{user_id}/purge", headers=_admin_headers())
        assert second.status_code == 200
        assert second.json()["data"] == {
            "in_app_notifications_deleted": 0, "notification_deliveries_deleted": 0,
            "device_tokens_deleted": 0, "notification_preferences_deleted": 0,
            "campaigns_recipient_reference_removed": 0, "purged_subject_tombstone_new": 0,
            "notification_condition_states_deleted": 0,
        }

    async with database.session_scope() as session:
        assert await NotificationPreferenceRepository(session).get_for_user(user_id) is None
        assert await DeviceTokenRepository(session).list_all_for_user(user_id) == []
    await database.dispose()
