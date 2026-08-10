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
import redis as sync_redis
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
from sendlo_shared.exceptions import ExternalServiceException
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

    Real, non-rolled-back DB (see module docstring) — a fixed default
    `instagram_user_id` would now correctly collide across different
    tests' random users, since accounts have single-owner enforcement.
    Each test gets its own account unless it deliberately reuses the same
    `_override_graph_client` fixture value across multiple connect calls
    within itself (see `test_callback_rejects_account_already_connected_to_another_user`).
    """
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


@pytest.fixture(autouse=True)
def _reset_rate_limits():
    """Flushes Redis before every test — this file adds several tests that
    each call POST /oauth/connect (10/60s/IP), which would otherwise trip
    the rate limiter partway through an unrelated later test in the same
    run. Sync client to sidestep the TestClient's own event loop, same
    reasoning as auth-service's identical fixture.
    """
    sync_redis.Redis.from_url(get_settings().redis_url).flushdb()
    yield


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


def test_full_connect_and_callback_flow(client, _override_graph_client):
    """Success now redirects (302) instead of returning JSON — the frontend
    learns the outcome from the redirect's query param, then fetches real
    state via GET /accounts, not from the callback body itself."""
    connect_response = client.post("/api/v1/oauth/connect", headers=_auth_header())
    authorization_url = connect_response.json()["data"]["authorization_url"]
    state = authorization_url.split("state=")[1]

    callback_response = client.get(
        "/api/v1/oauth/callback", params={"code": "test-code", "state": state}, follow_redirects=False
    )
    assert callback_response.status_code == 302
    location = callback_response.headers["location"]
    assert location.startswith(get_settings().instagram_connect_web_redirect_url)
    assert "instagram=connected" in location
    # No OAuth code/token ever reaches the redirect the browser is sent to.
    assert "code=" not in location
    assert "test-code" not in location
    assert "token" not in location.lower()


def test_callback_redirect_defaults_to_web_platform(client, _override_graph_client):
    """/oauth/connect was never given a platform, so it defaults to "web" —
    the callback's redirect must land on the web destination."""
    connect_response = client.post("/api/v1/oauth/connect", headers=_auth_header())
    state = connect_response.json()["data"]["authorization_url"].split("state=")[1]

    response = client.get(
        "/api/v1/oauth/callback", params={"code": "test-code", "state": state}, follow_redirects=False
    )
    assert response.headers["location"].startswith(get_settings().instagram_connect_web_redirect_url)


@pytest.mark.parametrize(
    "platform,expected_base_setting",
    [
        ("web", "instagram_connect_web_redirect_url"),
        ("ios", "instagram_connect_ios_redirect_url"),
        ("android", "instagram_connect_android_redirect_url"),
    ],
)
def test_callback_redirects_to_platform_that_initiated_connect(
    client, _override_graph_client, platform, expected_base_setting
):
    connect_response = client.post(
        "/api/v1/oauth/connect", headers=_auth_header(), json={"platform": platform}
    )
    state = connect_response.json()["data"]["authorization_url"].split("state=")[1]

    response = client.get(
        "/api/v1/oauth/callback", params={"code": "test-code", "state": state}, follow_redirects=False
    )
    assert response.status_code == 302
    expected_base = getattr(get_settings(), expected_base_setting)
    assert response.headers["location"].startswith(expected_base)
    assert "instagram=connected" in response.headers["location"]


def test_connect_rejects_unknown_platform(client):
    response = client.post(
        "/api/v1/oauth/connect", headers=_auth_header(), json={"platform": "smart-fridge"}
    )
    assert response.status_code == 422


def test_callback_with_invalid_state_redirects_to_failure(client):
    """Invalid state can't be correlated to any platform, so it must fall
    back to the web failure destination rather than 500/401-ing raw at the
    browser."""
    response = client.get(
        "/api/v1/oauth/callback",
        params={"code": "test-code", "state": "bogus-state"},
        follow_redirects=False,
    )
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith(get_settings().instagram_connect_web_redirect_url)
    assert "instagram=failed" in location
    assert "reason=invalid_state" in location


def test_callback_with_missing_params_redirects_to_failure(client):
    response = client.get("/api/v1/oauth/callback", follow_redirects=False)
    assert response.status_code == 302
    assert "reason=invalid_state" in response.headers["location"]


def test_callback_with_meta_denial_redirects_with_denied_reason(client, _override_graph_client):
    connect_response = client.post("/api/v1/oauth/connect", headers=_auth_header())
    state = connect_response.json()["data"]["authorization_url"].split("state=")[1]

    response = client.get(
        "/api/v1/oauth/callback",
        params={"error": "access_denied", "error_description": "User denied the request", "state": state},
        follow_redirects=False,
    )
    assert response.status_code == 302
    location = response.headers["location"]
    assert "instagram=failed" in location
    assert "reason=denied" in location
    # Meta's raw error_description must never reach the redirect.
    assert "error_description" not in location
    assert "User+denied" not in location and "User%20denied" not in location


def test_callback_with_other_meta_error_redirects_with_oauth_error_reason(client, _override_graph_client):
    connect_response = client.post("/api/v1/oauth/connect", headers=_auth_header())
    state = connect_response.json()["data"]["authorization_url"].split("state=")[1]

    response = client.get(
        "/api/v1/oauth/callback",
        params={"error": "server_error", "state": state},
        follow_redirects=False,
    )
    assert "reason=oauth_error" in response.headers["location"]


def test_callback_account_type_not_supported_redirects_with_reason(client, _override_graph_client):
    _override_graph_client.account_details = {
        "user_id": "fake-ig-user-id", "username": "joe", "account_type": "PERSONAL",
    }
    connect_response = client.post("/api/v1/oauth/connect", headers=_auth_header())
    state = connect_response.json()["data"]["authorization_url"].split("state=")[1]

    response = client.get(
        "/api/v1/oauth/callback", params={"code": "test-code", "state": state}, follow_redirects=False
    )
    assert response.status_code == 302
    assert "reason=account_type_not_supported" in response.headers["location"]


def test_callback_token_exchange_failure_redirects_with_reason(client, _override_graph_client):
    _override_graph_client.raise_on_get_account_details = ExternalServiceException("Meta is down")
    connect_response = client.post("/api/v1/oauth/connect", headers=_auth_header())
    state = connect_response.json()["data"]["authorization_url"].split("state=")[1]

    response = client.get(
        "/api/v1/oauth/callback", params={"code": "test-code", "state": state}, follow_redirects=False
    )
    assert response.status_code == 302
    assert "reason=token_exchange_failed" in response.headers["location"]


def test_callback_rejects_account_already_connected_to_another_user(client, _override_graph_client):
    """API-level ownership check: a second user connecting the same
    Instagram account (same fake graph client -> same instagram_user_id)
    must be redirected with the dedicated failure reason, and the redirect
    must not leak the original owner's user id or any account details."""
    first_connect = client.post("/api/v1/oauth/connect", headers=_auth_header())
    first_state = first_connect.json()["data"]["authorization_url"].split("state=")[1]
    first_callback = client.get(
        "/api/v1/oauth/callback",
        params={"code": "test-code", "state": first_state},
        follow_redirects=False,
    )
    assert "instagram=connected" in first_callback.headers["location"]

    second_connect = client.post("/api/v1/oauth/connect", headers=_auth_header())
    second_state = second_connect.json()["data"]["authorization_url"].split("state=")[1]
    second_callback = client.get(
        "/api/v1/oauth/callback",
        params={"code": "another-test-code", "state": second_state},
        follow_redirects=False,
    )

    assert second_callback.status_code == 302
    location = second_callback.headers["location"]
    assert "instagram=failed" in location
    assert "reason=instagram_already_connected" in location
    assert "workspace" not in location.lower()
    assert "user" not in location.lower()
    assert "already connected" not in location  # the human message text must never leak into the URL


def test_accounts_requires_authentication(client):
    response = client.get("/api/v1/accounts")
    assert response.status_code == 401


def test_list_accounts_and_disconnect(client):
    headers = _auth_header()
    connect_response = client.post("/api/v1/oauth/connect", headers=headers)
    state = connect_response.json()["data"]["authorization_url"].split("state=")[1]
    client.get(
        "/api/v1/oauth/callback", params={"code": "test-code", "state": state}, follow_redirects=False
    )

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
    client.get(
        "/api/v1/oauth/callback", params={"code": "test-code", "state": state}, follow_redirects=False
    )
    account_id = client.get("/api/v1/accounts", headers=headers).json()["data"][0]["id"]

    response = client.post(f"/api/v1/accounts/{account_id}/refresh-profile", headers=headers)

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["followers_count"] == 1234
    assert data["profile_picture_url"] == "https://example.com/fake-profile.jpg"


def test_refresh_profile_requires_authentication(client):
    response = client.post(f"/api/v1/accounts/{uuid.uuid4()}/refresh-profile")
    assert response.status_code == 401
