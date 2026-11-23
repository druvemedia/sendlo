"""End-to-end HTTP tests for the GMB invalid_grant fix, against the real app +
real Postgres/Redis (real commits, like `test_locations_api.py`). Google is a
`FakeGoogleBusinessProfileClient`.

The central property: `GET /gmb/accounts/{id}/locations` with a dead refresh
grant returns 409 `GOOGLE_AUTH_FAILED` (it used to be a 502 "unexpected
response shape"), and the account is marked disconnected even though the
request's own DB session rolls back on that error.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

import app.api.deps as deps
import app.api.v1.locations as locations_router
import app.api.v1.oauth as oauth_router
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.google_client import (
    GoogleOAuthConfigurationError,
    GoogleOAuthGrantInvalidError,
    GoogleOAuthTransientError,
)
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.redis import RedisClient
from sendlo_shared.security import create_access_token
from tests.fake_google_client import FakeGoogleBusinessProfileClient

_FAR_FUTURE = datetime(2099, 1, 1, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _api_env(monkeypatch):
    fresh_redis = RedisClient(get_settings().redis_url)
    monkeypatch.setattr(deps, "redis_client", fresh_redis)
    monkeypatch.setattr(locations_router, "redis_client", fresh_redis)
    monkeypatch.setattr(oauth_router, "redis_client", fresh_redis)
    overrides = (
        locations_router.discover_locations_rate_limit,
        oauth_router.callback_rate_limit,
        oauth_router.connect_rate_limit,
    )
    for dependency in overrides:
        app.dependency_overrides[dependency] = lambda: None
    yield
    for dependency in overrides:
        app.dependency_overrides.pop(dependency, None)


def _auth_header(user_id: uuid.UUID) -> dict[str, str]:
    settings = get_settings()
    token = create_access_token(
        subject=str(user_id),
        secret_key=settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()),
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


def _run(coro_factory):
    async def _impl():
        try:
            return await coro_factory()
        finally:
            await database.dispose()

    return asyncio.run(_impl())


def _oauth_service(session, google_client) -> GmbOAuthService:
    return GmbOAuthService(
        settings=get_settings(),
        oauth_state_repo=OAuthStateRepository(session),
        gmb_account_repo=GmbAccountRepository(session),
        google_client=google_client,
    )


def _connect_account(user_id: uuid.UUID, google_client: FakeGoogleBusinessProfileClient, *, expired: bool) -> str:
    async def _impl() -> str:
        async with database.session_scope() as session:
            service = _oauth_service(session, google_client)
            url = await service.create_connect_request(user_id=user_id)
            account = await service.handle_callback(code="auth-code", state=url.split("state=")[1])
            if expired:
                account.token_expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
            return str(account.id)

    return _run(_impl)


def _new_state(user_id: uuid.UUID, google_client) -> str:
    async def _impl() -> str:
        async with database.session_scope() as session:
            url = await _oauth_service(session, google_client).create_connect_request(user_id=user_id)
            return url.split("state=")[1]

    return _run(_impl)


def _account_row(account_id: str) -> GmbAccount:
    async def _impl() -> GmbAccount:
        async with database.session_scope() as session:
            return await session.get(GmbAccount, uuid.UUID(account_id))

    return _run(_impl)


def _neutralize_review_sync(account_id: str) -> None:
    async def _impl() -> None:
        async with database.session_scope() as session:
            await session.execute(
                update(GmbLocation)
                .where(GmbLocation.gmb_account_id == uuid.UUID(account_id))
                .values(next_review_sync_at=_FAR_FUTURE)
            )

    _run(_impl)


def _locations(account_id: str, user_id: uuid.UUID):
    with TestClient(app) as client:
        return client.get(f"/api/v1/gmb/accounts/{account_id}/locations", headers=_auth_header(user_id))


def _assert_error_envelope(body: dict) -> None:
    assert body["success"] is False
    assert {"success", "message", "data", "errors", "metadata"} <= set(body)
    assert body["metadata"]["request_id"]


def _assert_sanitized(text: str) -> None:
    assert "oauth2.googleapis.com" not in text
    assert "unexpected response shape" not in text
    for secret in ("fake-refresh-token", "fake-access-token", "refreshed-", "client_secret", "local-test-secret"):
        assert secret not in text


# ----------------------------------------------------------------------
# invalid_grant
# ----------------------------------------------------------------------
def test_invalid_grant_returns_409_google_auth_failed_and_disconnects_despite_rollback(monkeypatch):
    fake = FakeGoogleBusinessProfileClient()
    monkeypatch.setattr(deps, "google_client", fake)
    user_id = uuid.uuid4()
    account_id = _connect_account(user_id, fake, expired=True)
    fake.refresh_should_fail = True

    resp = _locations(account_id, user_id)

    assert resp.status_code == 409, resp.text
    body = resp.json()
    _assert_error_envelope(body)
    assert body["errors"][0]["code"] == "GOOGLE_AUTH_FAILED"
    assert body["errors"][0]["reason"] == "GOOGLE_AUTH_FAILED"
    assert "Reconnect the Google account" in body["message"]
    _assert_sanitized(resp.text)
    # The request session rolled back; the independent transaction did not.
    assert _account_row(account_id).connected is False
    assert fake.refresh_calls == 1


def test_second_call_after_retirement_is_409_account_disconnected_with_zero_token_calls(monkeypatch):
    fake = FakeGoogleBusinessProfileClient()
    monkeypatch.setattr(deps, "google_client", fake)
    user_id = uuid.uuid4()
    account_id = _connect_account(user_id, fake, expired=True)
    fake.refresh_should_fail = True
    assert _locations(account_id, user_id).status_code == 409

    resp = _locations(account_id, user_id)

    assert resp.status_code == 409, resp.text
    body = resp.json()
    _assert_error_envelope(body)
    assert body["errors"][0]["reason"] == "ACCOUNT_DISCONNECTED"
    assert fake.refresh_calls == 1  # no further call to Google's token endpoint


def test_disconnected_account_makes_no_google_call(monkeypatch):
    fake = FakeGoogleBusinessProfileClient()
    monkeypatch.setattr(deps, "google_client", fake)
    user_id = uuid.uuid4()
    account_id = _connect_account(user_id, fake, expired=True)
    with TestClient(app) as client:
        assert client.post(f"/api/v1/gmb/accounts/{account_id}/disconnect", headers=_auth_header(user_id)).status_code == 200

    resp = _locations(account_id, user_id)

    assert resp.status_code == 409
    assert resp.json()["errors"][0]["reason"] == "ACCOUNT_DISCONNECTED"
    assert fake.refresh_calls == 0


# ----------------------------------------------------------------------
# Non-grant failures keep 502 and the account
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "refresh_error",
    [
        GoogleOAuthTransientError(
            "Google's sign-in service is temporarily unavailable. Please try again shortly.",
            grant_type="refresh_token",
            http_status=503,
        ),
        GoogleOAuthTransientError(
            "Google's sign-in service is temporarily unavailable. Please try again shortly.",
            grant_type="refresh_token",
            oauth_error="timeout",
        ),
        GoogleOAuthConfigurationError(
            "Google sign-in is unavailable because of a server configuration problem. Please contact support.",
            grant_type="refresh_token",
            http_status=401,
            oauth_error="invalid_client",
        ),
    ],
    ids=["503", "timeout", "invalid_client"],
)
def test_transient_and_configuration_failures_stay_502_and_keep_the_account_connected(monkeypatch, refresh_error):
    fake = FakeGoogleBusinessProfileClient()
    monkeypatch.setattr(deps, "google_client", fake)
    user_id = uuid.uuid4()
    account_id = _connect_account(user_id, fake, expired=True)
    fake.refresh_error = refresh_error

    resp = _locations(account_id, user_id)

    assert resp.status_code == 502, resp.text
    _assert_error_envelope(resp.json())
    assert resp.json()["errors"][0]["code"] == "EXTERNAL_SERVICE_ERROR"
    _assert_sanitized(resp.text)
    assert _account_row(account_id).connected is True


def test_healthy_account_is_unaffected_by_another_accounts_dead_grant(monkeypatch):
    dead = FakeGoogleBusinessProfileClient()
    dead.refresh_should_fail = True
    healthy = FakeGoogleBusinessProfileClient()
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    dead_id = _connect_account(user_a, dead, expired=True)
    healthy_id = _connect_account(user_b, healthy, expired=True)

    monkeypatch.setattr(deps, "google_client", dead)
    assert _locations(dead_id, user_a).status_code == 409
    monkeypatch.setattr(deps, "google_client", healthy)
    resp = _locations(healthy_id, user_b)
    _neutralize_review_sync(healthy_id)

    assert resp.status_code == 200, resp.text
    assert _account_row(healthy_id).connected is True
    assert _account_row(dead_id).connected is False


# ----------------------------------------------------------------------
# Reconnect / callback
# ----------------------------------------------------------------------
def test_reconnect_after_retirement_restores_discovery(monkeypatch):
    fake = FakeGoogleBusinessProfileClient(refresh_token="dead-grant-refresh-token")
    monkeypatch.setattr(deps, "google_client", fake)
    user_id = uuid.uuid4()
    account_id = _connect_account(user_id, fake, expired=True)
    fake.refresh_should_fail = True
    assert _locations(account_id, user_id).status_code == 409

    fake.refresh_should_fail = False
    fake.refresh_token = "new-grant-refresh-token"
    state = _new_state(user_id, fake)
    with TestClient(app) as client:
        callback = client.get(
            "/api/v1/gmb/oauth/callback", params={"code": "new-auth-code", "state": state}, follow_redirects=False
        )
    assert callback.status_code == 302
    assert parse_qs(urlparse(callback.headers["location"]).query)["gmb"] == ["connected"]

    row = _account_row(account_id)
    assert row.connected is True and row.refresh_token == "new-grant-refresh-token"
    resp = _locations(account_id, user_id)
    _neutralize_review_sync(account_id)
    assert resp.status_code == 200, resp.text


def test_callback_with_invalid_grant_redirects_token_exchange_failed_and_keeps_existing_account(monkeypatch):
    fake = FakeGoogleBusinessProfileClient()
    monkeypatch.setattr(deps, "google_client", fake)
    user_id = uuid.uuid4()
    account_id = _connect_account(user_id, fake, expired=False)
    fake.exchange_error = GoogleOAuthGrantInvalidError(
        "Google rejected the sign-in attempt. Start connecting the Google account again.",
        grant_type="authorization_code",
        http_status=400,
        oauth_error="invalid_grant",
    )
    state = _new_state(user_id, fake)

    with TestClient(app) as client:
        callback = client.get(
            "/api/v1/gmb/oauth/callback", params={"code": "expired-code", "state": state}, follow_redirects=False
        )

    assert callback.status_code == 302
    query = parse_qs(urlparse(callback.headers["location"]).query)
    assert query == {"gmb": ["failed"], "reason": ["token_exchange_failed"]}
    assert "expired-code" not in callback.headers["location"]
    assert _account_row(account_id).connected is True


@pytest.mark.parametrize(
    "exchange_error",
    [
        GoogleOAuthConfigurationError("cfg", grant_type="authorization_code", http_status=400, oauth_error="redirect_uri_mismatch"),
        GoogleOAuthConfigurationError("cfg", grant_type="authorization_code", http_status=401, oauth_error="invalid_client"),
        GoogleOAuthTransientError("down", grant_type="authorization_code", http_status=503),
    ],
    ids=["redirect_uri_mismatch", "invalid_client", "503"],
)
def test_callback_exchange_failures_redirect_token_exchange_failed(monkeypatch, exchange_error):
    fake = FakeGoogleBusinessProfileClient()
    fake.exchange_error = exchange_error
    monkeypatch.setattr(deps, "google_client", fake)
    state = _new_state(uuid.uuid4(), fake)

    with TestClient(app) as client:
        callback = client.get("/api/v1/gmb/oauth/callback", params={"code": "c", "state": state}, follow_redirects=False)

    assert callback.status_code == 302
    assert parse_qs(urlparse(callback.headers["location"]).query)["reason"] == ["token_exchange_failed"]
