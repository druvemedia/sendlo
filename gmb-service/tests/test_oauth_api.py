"""GMB-1: end-to-end HTTP tests for `/gmb/oauth/*` and `/gmb/accounts/*`,
against the real app + real Postgres/Redis. Mirrors
`test_gmb_reply_api.py`'s seeding posture: real-commit `asyncio.run`
blocks via `database.session_scope()`, then a real `TestClient`.

Uses the real `GmbOAuthService`/`GoogleBusinessProfileClient` wiring —
Google itself is stood in for by monkeypatching `app.api.deps.google_client`
(actually `app.core.google_client.google_client`, imported by `deps.py`)
with `FakeGoogleBusinessProfileClient`, the same fake used by the
service-layer tests — so this file genuinely exercises the router, the
rate limiters, the redirect construction, and the real DB, not just the
service layer in isolation.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from fastapi.testclient import TestClient

import app.api.deps as deps
import app.api.v1.oauth as oauth_router
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.exceptions import ConflictException, ExternalServiceException, UnauthorizedException
from sendlo_shared.redis import RedisClient
from sendlo_shared.security import create_access_token
from tests.fake_google_client import FakeGoogleBusinessProfileClient


@pytest.fixture(autouse=True)
def _oauth_api_env(monkeypatch):
    # Fresh Redis client per test — the module singleton's pool would be
    # reused across TestClient event loops and break (same reasoning as
    # test_gmb_reply_api.py's own fixture).
    fresh_redis = RedisClient(get_settings().redis_url)
    monkeypatch.setattr(deps, "redis_client", fresh_redis)
    monkeypatch.setattr(oauth_router, "redis_client", fresh_redis)
    # Disabled by default — same reasoning as test_gmb_reply_api.py's own
    # fixture: the real rate limiter is Redis-backed and scoped
    # process-wide (`scope="gmb-oauth-connect"`/`"gmb-oauth-callback"`),
    # so every test in this file sharing it would collide with every
    # other. The two tests that specifically exercise rate limiting
    # remove these overrides for their own duration.
    app.dependency_overrides[oauth_router.connect_rate_limit] = lambda: None
    app.dependency_overrides[oauth_router.callback_rate_limit] = lambda: None
    yield
    app.dependency_overrides.pop(oauth_router.connect_rate_limit, None)
    app.dependency_overrides.pop(oauth_router.callback_rate_limit, None)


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


def _use_fake_google_client(monkeypatch, client: FakeGoogleBusinessProfileClient) -> None:
    # `deps.py` did `from app.core.google_client import google_client`, so
    # it holds its own name bound to that object — patching
    # `app.core.google_client.google_client` alone would NOT affect what
    # `deps.get_oauth_service`/`get_location_service` actually use. Patch
    # the name where it's looked up.
    monkeypatch.setattr(deps, "google_client", client)


def _get_state_for_user(user_id: uuid.UUID) -> str:
    async def _impl() -> str:
        async with database.session_scope() as session:
            repo = OAuthStateRepository(session)
            state_record = await repo.create(user_id=user_id, expires_in_minutes=10)
            await session.commit()
            state = state_record.state
        # Dispose the engine before returning to a separate TestClient
        # context — same reasoning as `_connect_account`/
        # test_gmb_reply_api.py's seeding helpers: a later TestClient runs
        # its own event loop, and SQLAlchemy's async connection pool
        # cannot be reused across loops.
        await database.dispose()
        return state

    return asyncio.run(_impl())


def _connect_account(user_id: uuid.UUID, google_user_id: str | None = None) -> dict:
    async def _impl() -> dict:
        async with database.session_scope() as session:
            client = FakeGoogleBusinessProfileClient(google_user_id=google_user_id)
            oauth_service = GmbOAuthService(
                settings=get_settings(),
                oauth_state_repo=OAuthStateRepository(session),
                gmb_account_repo=GmbAccountRepository(session),
                google_client=client,
            )
            url = await oauth_service.create_connect_request(user_id=user_id)
            state = url.split("state=")[1]
            account = await oauth_service.handle_callback(code="auth-code", state=state)
            out = {"account_id": str(account.id), "access_token": account.access_token}
        await database.dispose()
        return out

    return asyncio.run(_impl())


# ----------------------------------------------------------------------
# POST /gmb/oauth/connect
# ----------------------------------------------------------------------
def test_connect_requires_authentication():
    with TestClient(app) as client:
        resp = client.post("/api/v1/gmb/oauth/connect")
    assert resp.status_code == 401


def test_connect_returns_authorization_url_with_state():
    user_id = uuid.uuid4()
    with TestClient(app) as client:
        resp = client.post("/api/v1/gmb/oauth/connect", headers=_auth_header(user_id))
    assert resp.status_code == 200, resp.text
    url = resp.json()["data"]["authorization_url"]
    assert "state=" in url


def test_connect_is_rate_limited():
    app.dependency_overrides.pop(oauth_router.connect_rate_limit, None)
    user_id = uuid.uuid4()
    with TestClient(app) as client:
        responses = [
            client.post("/api/v1/gmb/oauth/connect", headers=_auth_header(user_id)) for _ in range(11)
        ]
    assert responses[-1].status_code == 429
    assert all(r.status_code == 200 for r in responses[:10])


def test_connect_never_returns_client_secret():
    user_id = uuid.uuid4()
    with TestClient(app) as client:
        resp = client.post("/api/v1/gmb/oauth/connect", headers=_auth_header(user_id))
    body = resp.text
    assert get_settings().gmb_client_secret not in body or get_settings().gmb_client_secret == ""


# ----------------------------------------------------------------------
# GET /gmb/oauth/callback
# ----------------------------------------------------------------------
def test_callback_is_public_no_auth_required(monkeypatch):
    _use_fake_google_client(monkeypatch, FakeGoogleBusinessProfileClient())
    with TestClient(app, follow_redirects=False) as client:
        resp = client.get("/api/v1/gmb/oauth/callback", params={"state": "unknown-state"})
    assert resp.status_code == 302  # reached the handler, not blocked by auth


def test_callback_success_redirects_connected(monkeypatch):
    _use_fake_google_client(monkeypatch, FakeGoogleBusinessProfileClient())
    user_id = uuid.uuid4()
    state = _get_state_for_user(user_id)
    with TestClient(app, follow_redirects=False) as client:
        resp = client.get("/api/v1/gmb/oauth/callback", params={"code": "auth-code", "state": state})
    assert resp.status_code == 302
    assert "gmb=connected" in resp.headers["location"]


def test_callback_google_denial_redirects_with_reason(monkeypatch):
    _use_fake_google_client(monkeypatch, FakeGoogleBusinessProfileClient())
    user_id = uuid.uuid4()
    state = _get_state_for_user(user_id)
    with TestClient(app, follow_redirects=False) as client:
        resp = client.get(
            "/api/v1/gmb/oauth/callback", params={"error": "access_denied", "state": state}
        )
    assert resp.status_code == 302
    location = resp.headers["location"]
    assert "gmb=failed" in location
    assert "reason=denied" in location


def test_callback_missing_params_redirects_invalid_state(monkeypatch):
    _use_fake_google_client(monkeypatch, FakeGoogleBusinessProfileClient())
    with TestClient(app, follow_redirects=False) as client:
        resp = client.get("/api/v1/gmb/oauth/callback")
    assert resp.status_code == 302
    assert "reason=invalid_state" in resp.headers["location"]


def test_callback_unknown_state_redirects_invalid_state(monkeypatch):
    _use_fake_google_client(monkeypatch, FakeGoogleBusinessProfileClient())
    with TestClient(app, follow_redirects=False) as client:
        resp = client.get(
            "/api/v1/gmb/oauth/callback", params={"code": "auth-code", "state": "never-issued"}
        )
    assert resp.status_code == 302
    assert "reason=invalid_state" in resp.headers["location"]


def test_callback_reused_state_redirects_invalid_state(monkeypatch):
    _use_fake_google_client(monkeypatch, FakeGoogleBusinessProfileClient())
    user_id = uuid.uuid4()
    state = _get_state_for_user(user_id)
    with TestClient(app, follow_redirects=False) as client:
        first = client.get("/api/v1/gmb/oauth/callback", params={"code": "auth-code", "state": state})
        second = client.get("/api/v1/gmb/oauth/callback", params={"code": "auth-code", "state": state})
    assert first.status_code == 302 and "gmb=connected" in first.headers["location"]
    assert second.status_code == 302 and "reason=invalid_state" in second.headers["location"]


def test_callback_already_connected_conflict_redirects(monkeypatch):
    shared_google_user_id = "google-shared-for-conflict"
    _use_fake_google_client(
        monkeypatch, FakeGoogleBusinessProfileClient(google_user_id=shared_google_user_id)
    )
    owner_id = uuid.uuid4()
    intruder_id = uuid.uuid4()
    # Both states seeded up front, before opening the TestClient — seeding
    # mid-test (inside an open TestClient block) would mix a second
    # `asyncio.run()`-driven DB session with the TestClient's own event
    # loop; every other seeding helper in this file avoids that the same
    # way.
    owner_state = _get_state_for_user(owner_id)
    intruder_state = _get_state_for_user(intruder_id)
    with TestClient(app, follow_redirects=False) as client:
        client.get("/api/v1/gmb/oauth/callback", params={"code": "auth-code-1", "state": owner_state})
        resp = client.get(
            "/api/v1/gmb/oauth/callback", params={"code": "auth-code-2", "state": intruder_state}
        )
    assert resp.status_code == 302
    assert "reason=gmb_already_connected" in resp.headers["location"]


def test_callback_token_exchange_failure_redirects(monkeypatch):
    class _FailingExchangeClient(FakeGoogleBusinessProfileClient):
        async def exchange_code_for_tokens(self, *, code: str) -> dict:
            raise ExternalServiceException("Google token exchange failed: invalid_grant")

    _use_fake_google_client(monkeypatch, _FailingExchangeClient())
    user_id = uuid.uuid4()
    state = _get_state_for_user(user_id)
    with TestClient(app, follow_redirects=False) as client:
        resp = client.get("/api/v1/gmb/oauth/callback", params={"code": "bad-code", "state": state})
    assert resp.status_code == 302
    assert "reason=token_exchange_failed" in resp.headers["location"]


def test_callback_never_exposes_code_or_token_in_redirect(monkeypatch):
    _use_fake_google_client(monkeypatch, FakeGoogleBusinessProfileClient())
    user_id = uuid.uuid4()
    state = _get_state_for_user(user_id)
    with TestClient(app, follow_redirects=False) as client:
        resp = client.get(
            "/api/v1/gmb/oauth/callback", params={"code": "super-secret-auth-code", "state": state}
        )
    location = resp.headers["location"]
    assert "super-secret-auth-code" not in location
    assert "access_token" not in location
    assert "refresh_token" not in location
    assert state not in location


def test_callback_is_rate_limited():
    app.dependency_overrides.pop(oauth_router.callback_rate_limit, None)
    with TestClient(app) as client:
        responses = [
            client.get(
                "/api/v1/gmb/oauth/callback",
                params={"state": f"nonexistent-{i}"},
                follow_redirects=False,
            )
            for i in range(21)
        ]
    assert responses[-1].status_code == 429
    assert all(r.status_code == 302 for r in responses[:20])


# ----------------------------------------------------------------------
# GET /gmb/accounts, POST /gmb/accounts/{id}/disconnect
# ----------------------------------------------------------------------
def test_list_accounts_requires_authentication():
    with TestClient(app) as client:
        resp = client.get("/api/v1/gmb/accounts")
    assert resp.status_code == 401


def test_list_accounts_returns_only_callers_own_accounts():
    owner_id = uuid.uuid4()
    other_id = uuid.uuid4()
    _connect_account(owner_id)
    _connect_account(other_id)

    with TestClient(app) as client:
        resp = client.get("/api/v1/gmb/accounts", headers=_auth_header(owner_id))

    assert resp.status_code == 200
    accounts = resp.json()["data"]
    assert len(accounts) == 1


def test_list_accounts_response_never_carries_token_values():
    owner_id = uuid.uuid4()
    seeded = _connect_account(owner_id)
    with TestClient(app) as client:
        resp = client.get("/api/v1/gmb/accounts", headers=_auth_header(owner_id))
    body = resp.text
    assert seeded["access_token"] not in body
    assert "access_token" not in resp.json()["data"][0]
    assert "refresh_token" not in resp.json()["data"][0]


def test_disconnect_requires_authentication():
    with TestClient(app) as client:
        resp = client.post(f"/api/v1/gmb/accounts/{uuid.uuid4()}/disconnect")
    assert resp.status_code == 401


def test_disconnect_own_account_succeeds(monkeypatch):
    # `disconnect` best-effort revokes the token via the real Google
    # client singleton unless replaced — swap in the fake so this doesn't
    # attempt a real network call.
    _use_fake_google_client(monkeypatch, FakeGoogleBusinessProfileClient())
    owner_id = uuid.uuid4()
    seeded = _connect_account(owner_id)
    with TestClient(app) as client:
        resp = client.post(
            f"/api/v1/gmb/accounts/{seeded['account_id']}/disconnect", headers=_auth_header(owner_id)
        )
    assert resp.status_code == 200


def test_disconnect_rejects_other_users_account():
    owner_id = uuid.uuid4()
    seeded = _connect_account(owner_id)
    intruder_id = uuid.uuid4()
    with TestClient(app) as client:
        resp = client.post(
            f"/api/v1/gmb/accounts/{seeded['account_id']}/disconnect", headers=_auth_header(intruder_id)
        )
    assert resp.status_code == 404
