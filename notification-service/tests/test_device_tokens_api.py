"""API-layer tests for `/api/v1/notifications/device-tokens` — creator-
facing, JWT-authenticated (plan §6b, Gate 5). Same JWT-minting and
TestClient-lifecycle discipline as `test_notification_preferences_api.py`:
these commit to the shared dev DB via the app's own `get_db`/`database.
session_scope()` machinery, so each test cleans up its own row afterward.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.device_token import DeviceToken
from sendlo_shared.security import create_access_token

settings = get_settings()


def _auth_header(user_id: uuid.UUID) -> dict[str, str]:
    token = create_access_token(
        subject=str(user_id), secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()), issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


async def _cleanup(user_ids: list[uuid.UUID]) -> None:
    async with database.session_scope() as session:
        await session.execute(DeviceToken.__table__.delete().where(DeviceToken.user_id.in_(user_ids)))
    await database.dispose()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_register_device_token_requires_authentication(client):
    response = client.post(
        "/api/v1/notifications/device-tokens",
        json={"platform": "IOS", "device_id": "d1", "credential": {"device_token": "cc" * 32}},
    )
    assert response.status_code == 401


def test_unregister_device_token_requires_authentication(client):
    assert client.delete(f"/api/v1/notifications/device-tokens/{uuid.uuid4()}").status_code == 401


@pytest.mark.asyncio
async def test_register_device_token_succeeds_and_never_echoes_credential():
    user_id = uuid.uuid4()
    with TestClient(app) as c:
        response = c.post(
            "/api/v1/notifications/device-tokens", headers=_auth_header(user_id),
            json={"platform": "IOS", "device_id": "device-1", "credential": {"device_token": "dd" * 32}},
        )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["platform"] == "IOS"
    assert data["device_id"] == "device-1"
    assert data["is_valid"] is True
    assert "credential" not in data

    await _cleanup([user_id])


@pytest.mark.asyncio
async def test_register_device_token_rejects_invalid_platform():
    user_id = uuid.uuid4()
    with TestClient(app) as c:
        response = c.post(
            "/api/v1/notifications/device-tokens", headers=_auth_header(user_id),
            json={"platform": "WINDOWS_PHONE", "device_id": "device-1", "credential": {}},
        )
    assert response.status_code == 422

    await _cleanup([user_id])


@pytest.mark.asyncio
async def test_registering_same_device_twice_upserts_not_duplicates():
    user_id = uuid.uuid4()
    with TestClient(app) as c:
        first = c.post(
            "/api/v1/notifications/device-tokens", headers=_auth_header(user_id),
            json={"platform": "IOS", "device_id": "device-1", "credential": {"device_token": "aa" * 32}},
        )
        second = c.post(
            "/api/v1/notifications/device-tokens", headers=_auth_header(user_id),
            json={"platform": "IOS", "device_id": "device-1", "credential": {"device_token": "bb" * 32}},
        )
    assert first.json()["data"]["id"] == second.json()["data"]["id"]

    await _cleanup([user_id])


@pytest.mark.asyncio
async def test_unregister_removes_the_token():
    user_id = uuid.uuid4()
    with TestClient(app) as c:
        register_resp = c.post(
            "/api/v1/notifications/device-tokens", headers=_auth_header(user_id),
            json={"platform": "ANDROID", "device_id": "device-1", "credential": {"registration_token": "fcm:" + "x" * 40}},
        )
        token_id = register_resp.json()["data"]["id"]

        delete_resp = c.delete(f"/api/v1/notifications/device-tokens/{token_id}", headers=_auth_header(user_id))
        assert delete_resp.status_code == 200

    await _cleanup([user_id])


@pytest.mark.asyncio
async def test_user_a_cannot_unregister_user_bs_device_token():
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    with TestClient(app) as c:
        register_resp = c.post(
            "/api/v1/notifications/device-tokens", headers=_auth_header(user_b),
            json={"platform": "IOS", "device_id": "device-1", "credential": {"device_token": "ee" * 32}},
        )
        token_id = register_resp.json()["data"]["id"]

        delete_resp = c.delete(f"/api/v1/notifications/device-tokens/{token_id}", headers=_auth_header(user_a))
        assert delete_resp.status_code == 404

    await _cleanup([user_a, user_b])
