"""API-layer tests for `GET /api/v1/instagram/status`, run against the real
app (real Postgres/Redis/RabbitMQ) with the FastAPI lifespan triggered. The
Meta Graph API boundary is swapped for `FakeInstagramGraphClient` via
`app.dependency_overrides`, same pattern as `test_oauth_api.py`.
"""

import uuid

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_oauth_service
from app.core.config import get_settings
from app.db.session import get_db
from app.main import app
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.oauth_service import InstagramOAuthService
from sendlo_shared.security import create_access_token
from tests.fake_graph_client import FakeInstagramGraphClient


def _auth_header() -> dict[str, str]:
    settings = get_settings()
    token = create_access_token(
        subject=str(uuid.uuid4()),
        secret_key=settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()),
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def _override_graph_client():
    # Real, non-rolled-back DB (see module docstring) — a fixed default
    # instagram_user_id would now correctly collide across different
    # tests' random users, since accounts have single-owner enforcement.
    # See test_media_api.py's identical fixture for the original rationale.
    fake_graph_client = FakeInstagramGraphClient(instagram_user_id=f"ig-{uuid.uuid4().hex[:8]}")

    def override(db: AsyncSession = Depends(get_db)) -> InstagramOAuthService:
        return InstagramOAuthService(
            settings=get_settings(),
            oauth_state_repo=OAuthStateRepository(db),
            instagram_account_repo=InstagramAccountRepository(db),
            graph_client=fake_graph_client,
            event_publisher=None,
        )

    app.dependency_overrides[get_oauth_service] = override
    yield fake_graph_client
    app.dependency_overrides.pop(get_oauth_service, None)


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_status_requires_authentication(client):
    response = client.get("/api/v1/instagram/status")
    assert response.status_code == 401


def test_status_not_connected_for_fresh_user(client):
    response = client.get("/api/v1/instagram/status", headers=_auth_header())
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["connected"] is False


def test_status_connected_after_oauth_flow(client):
    headers = _auth_header()
    connect_response = client.post("/api/v1/oauth/connect", headers=headers)
    state = connect_response.json()["data"]["authorization_url"].split("state=")[1]
    client.get(
        "/api/v1/oauth/callback", params={"code": "test-code", "state": state}, follow_redirects=False
    )

    response = client.get("/api/v1/instagram/status", headers=headers)
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["connected"] is True
    assert body["username"] == "fake_creator"
    assert body["account_type"] == "BUSINESS"
    assert body["token_valid"] is True
    assert body["webhook_subscribed"] is True


def test_status_not_connected_after_disconnect(client):
    headers = _auth_header()
    connect_response = client.post("/api/v1/oauth/connect", headers=headers)
    state = connect_response.json()["data"]["authorization_url"].split("state=")[1]
    client.get(
        "/api/v1/oauth/callback", params={"code": "test-code", "state": state}, follow_redirects=False
    )
    account_id = client.get("/api/v1/accounts", headers=headers).json()["data"][0]["id"]

    client.post(f"/api/v1/accounts/{account_id}/disconnect", headers=headers)

    response = client.get("/api/v1/instagram/status", headers=headers)
    assert response.json()["data"]["connected"] is False
