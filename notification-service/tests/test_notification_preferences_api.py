"""API-layer tests for `/api/v1/notifications/preferences` — creator-
facing, JWT-authenticated (plan §6b, Gate 4). Same JWT-minting and
TestClient-lifecycle discipline as `test_notifications_api.py`: these
commit to the shared dev DB via the app's own `get_db`/`database.
session_scope()` machinery (not the rolled-back `db_session` fixture), so
each test cleans up its own preference row afterward.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.notification_preference import NotificationPreference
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
        await session.execute(NotificationPreference.__table__.delete().where(NotificationPreference.user_id.in_(user_ids)))
    await database.dispose()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_get_preferences_requires_authentication(client):
    assert client.get("/api/v1/notifications/preferences").status_code == 401


def test_patch_preferences_requires_authentication(client):
    assert client.patch("/api/v1/notifications/preferences", json={"marketing_opt_in": True}).status_code == 401


@pytest.mark.asyncio
async def test_get_preferences_returns_sensible_defaults_for_new_user():
    user_id = uuid.uuid4()
    with TestClient(app) as c:
        response = c.get("/api/v1/notifications/preferences", headers=_auth_header(user_id))
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["marketing_opt_in"] is False
    assert data["optional_channels"] == {"email": True, "push": True, "in_app": True}

    await _cleanup([user_id])


@pytest.mark.asyncio
async def test_patch_preferences_updates_marketing_opt_in():
    user_id = uuid.uuid4()
    with TestClient(app) as c:
        response = c.patch(
            "/api/v1/notifications/preferences", headers=_auth_header(user_id), json={"marketing_opt_in": True}
        )
        assert response.status_code == 200
        assert response.json()["data"]["marketing_opt_in"] is True

        # Confirmed persisted, not just echoed back.
        refetch = c.get("/api/v1/notifications/preferences", headers=_auth_header(user_id))
        assert refetch.json()["data"]["marketing_opt_in"] is True

    await _cleanup([user_id])


@pytest.mark.asyncio
async def test_patch_preferences_updates_channel_preferences_without_resetting_others():
    user_id = uuid.uuid4()
    with TestClient(app) as c:
        c.patch(
            "/api/v1/notifications/preferences", headers=_auth_header(user_id),
            json={"optional_channels": {"email": False}},
        )
        response = c.patch(
            "/api/v1/notifications/preferences", headers=_auth_header(user_id),
            json={"optional_channels": {"in_app": False}},
        )
        assert response.status_code == 200
        assert response.json()["data"]["optional_channels"] == {"email": False, "push": True, "in_app": False}

    await _cleanup([user_id])


@pytest.mark.asyncio
async def test_patch_preferences_rejects_unknown_channel_key():
    user_id = uuid.uuid4()
    with TestClient(app) as c:
        response = c.patch(
            "/api/v1/notifications/preferences", headers=_auth_header(user_id),
            json={"optional_channels": {"carrier_pigeon": False}},
        )
    assert response.status_code == 422

    await _cleanup([user_id])


@pytest.mark.asyncio
async def test_user_a_cannot_read_or_change_user_bs_preferences():
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    with TestClient(app) as c:
        # User B opts into marketing.
        c.patch(
            "/api/v1/notifications/preferences", headers=_auth_header(user_b), json={"marketing_opt_in": True}
        )

        # User A has no way to address user B's row — every request only
        # ever resolves `user_id` from its OWN JWT, never a path/query
        # parameter — so user A's own preferences must still show defaults.
        response = c.get("/api/v1/notifications/preferences", headers=_auth_header(user_a))
        assert response.json()["data"]["marketing_opt_in"] is False

        # And user B's row is unaffected by user A's own default-creating read.
        b_response = c.get("/api/v1/notifications/preferences", headers=_auth_header(user_b))
        assert b_response.json()["data"]["marketing_opt_in"] is True

    await _cleanup([user_a, user_b])
