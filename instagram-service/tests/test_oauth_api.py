"""API-layer tests for `/api/v1/oauth/*` and `/api/v1/accounts/*`, run against
the real app (real Postgres/Redis/RabbitMQ) with the FastAPI lifespan
triggered. The Meta Graph API boundary is swapped for `FakeInstagramGraphClient`
via `app.dependency_overrides` — see that file's docstring for why.

A valid access token is minted directly with `sendlo_shared.security.jwt`
using the same secret/issuer/audience instagram-service is configured with,
simulating a token auth-service would have actually issued (this test
doesn't depend on auth-service being up).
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
    """Every test gets a fresh service built with `FakeInstagramGraphClient`,
    bypassing the real `InstagramGraphClient` singleton (no live Meta creds).

    Mirrors `get_oauth_service`'s exact shape (a function depending on
    `get_db`) so FastAPI still resolves a fresh, request-scoped `AsyncSession`
    per call — only the graph client is swapped.
    """
    fake_graph_client = FakeInstagramGraphClient()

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


def test_connect_requires_authentication(client):
    response = client.post("/api/v1/oauth/connect")
    assert response.status_code == 401


def test_connect_returns_authorization_url(client):
    response = client.post("/api/v1/oauth/connect", headers=_auth_header())
    assert response.status_code == 200
    assert "state=" in response.json()["data"]["authorization_url"]


def test_full_connect_and_callback_flow(client):
    connect_response = client.post("/api/v1/oauth/connect", headers=_auth_header())
    authorization_url = connect_response.json()["data"]["authorization_url"]
    state = authorization_url.split("state=")[1]

    callback_response = client.get(
        "/api/v1/oauth/callback", params={"code": "test-code", "state": state}
    )
    assert callback_response.status_code == 200
    assert callback_response.json()["data"]["instagram_user_id"] == "fake-ig-user-id"


def test_callback_with_invalid_state_does_not_500(client):
    response = client.get(
        "/api/v1/oauth/callback", params={"code": "test-code", "state": "bogus-state"}
    )
    assert response.status_code == 401


def test_callback_with_meta_error_param(client):
    response = client.get(
        "/api/v1/oauth/callback",
        params={"error": "access_denied", "error_description": "User denied the request"},
    )
    assert response.status_code == 200
    assert response.json()["data"]["error"] == "access_denied"


def test_accounts_requires_authentication(client):
    response = client.get("/api/v1/accounts")
    assert response.status_code == 401


def test_list_accounts_and_disconnect(client):
    headers = _auth_header()
    connect_response = client.post("/api/v1/oauth/connect", headers=headers)
    state = connect_response.json()["data"]["authorization_url"].split("state=")[1]
    client.get("/api/v1/oauth/callback", params={"code": "test-code", "state": state})

    list_response = client.get("/api/v1/accounts", headers=headers)
    assert list_response.status_code == 200
    accounts = list_response.json()["data"]
    assert len(accounts) == 1
    account_id = accounts[0]["id"]

    disconnect_response = client.post(
        f"/api/v1/accounts/{account_id}/disconnect", headers=headers
    )
    assert disconnect_response.status_code == 200


def test_refresh_profile_returns_updated_fields(client):
    headers = _auth_header()
    connect_response = client.post("/api/v1/oauth/connect", headers=headers)
    state = connect_response.json()["data"]["authorization_url"].split("state=")[1]
    callback_response = client.get(
        "/api/v1/oauth/callback", params={"code": "test-code", "state": state}
    )
    account_id = callback_response.json()["data"]["id"]

    response = client.post(f"/api/v1/accounts/{account_id}/refresh-profile", headers=headers)

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["followers_count"] == 1234
    assert data["profile_picture_url"] == "https://example.com/fake-profile.jpg"


def test_refresh_profile_requires_authentication(client):
    response = client.post(f"/api/v1/accounts/{uuid.uuid4()}/refresh-profile")
    assert response.status_code == 401
