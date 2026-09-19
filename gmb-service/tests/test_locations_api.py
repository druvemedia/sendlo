"""GMB-1: end-to-end HTTP tests for `/gmb/accounts/{id}/locations` and
`/gmb/locations/{id}/enable|disable`, against the real app + real
Postgres/Redis. Mirrors `test_oauth_api.py`'s seeding/env posture.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import update
from fastapi.testclient import TestClient

import app.api.deps as deps
import app.api.v1.locations as locations_router
from app.core.config import get_settings
from app.db.session import database
from app.models.gmb_location import GmbLocation
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.main import app
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.redis import RedisClient
from sendlo_shared.security import create_access_token
from tests.fake_google_client import FakeGoogleBusinessProfileClient

_FAR_FUTURE = datetime(2099, 1, 1, tzinfo=timezone.utc)


def _neutralize_review_sync_for_account(account_id: str) -> None:
    """This file real-commits `GmbLocation` rows via discovery (unlike the
    rollback-scoped `db_session` fixture other test files use) — a fresh
    row's `next_review_sync_at` defaults to NULL ("due immediately"),
    which `test_review_sync_worker.py`'s own global "sync every due
    location" test would otherwise sweep up. Same fixup
    `test_gmb_reply_api.py`/`test_gmb_post_api.py` already apply after
    their own real-commit seeding.
    """

    async def _impl() -> None:
        async with database.session_scope() as session:
            await session.execute(
                update(GmbLocation)
                .where(GmbLocation.gmb_account_id == uuid.UUID(account_id))
                .values(next_review_sync_at=_FAR_FUTURE)
            )
            await session.commit()
        await database.dispose()

    asyncio.run(_impl())


@pytest.fixture(autouse=True)
def _locations_api_env(monkeypatch):
    fresh_redis = RedisClient(get_settings().redis_url)
    monkeypatch.setattr(deps, "redis_client", fresh_redis)
    monkeypatch.setattr(locations_router, "redis_client", fresh_redis)
    app.dependency_overrides[locations_router.discover_locations_rate_limit] = lambda: None
    app.dependency_overrides[locations_router.enable_location_rate_limit] = lambda: None
    app.dependency_overrides[locations_router.disable_location_rate_limit] = lambda: None
    yield
    app.dependency_overrides.pop(locations_router.discover_locations_rate_limit, None)
    app.dependency_overrides.pop(locations_router.enable_location_rate_limit, None)
    app.dependency_overrides.pop(locations_router.disable_location_rate_limit, None)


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
    monkeypatch.setattr(deps, "google_client", client)


def _connect_account(user_id: uuid.UUID, google_client: FakeGoogleBusinessProfileClient) -> str:
    async def _impl() -> str:
        async with database.session_scope() as session:
            oauth_service = GmbOAuthService(
                settings=get_settings(),
                oauth_state_repo=OAuthStateRepository(session),
                gmb_account_repo=GmbAccountRepository(session),
                google_client=google_client,
            )
            url = await oauth_service.create_connect_request(user_id=user_id)
            state = url.split("state=")[1]
            account = await oauth_service.handle_callback(code="auth-code", state=state)
            account_id = str(account.id)
        await database.dispose()
        return account_id

    return asyncio.run(_impl())


# ----------------------------------------------------------------------
# GET /gmb/accounts/{account_id}/locations
# ----------------------------------------------------------------------
def test_discover_locations_requires_authentication():
    with TestClient(app) as client:
        resp = client.get(f"/api/v1/gmb/accounts/{uuid.uuid4()}/locations")
    assert resp.status_code == 401


def test_discover_locations_returns_discovered_locations(monkeypatch):
    fake_client = FakeGoogleBusinessProfileClient()
    _use_fake_google_client(monkeypatch, fake_client)
    user_id = uuid.uuid4()
    account_id = _connect_account(user_id, fake_client)

    with TestClient(app) as client:
        resp = client.get(f"/api/v1/gmb/accounts/{account_id}/locations", headers=_auth_header(user_id))
    _neutralize_review_sync_for_account(account_id)

    assert resp.status_code == 200, resp.text
    locations = resp.json()["data"]
    assert len(locations) == 1
    assert locations[0]["enabled"] is False
    assert locations[0]["google_location_resource"] == "accounts/12345/locations/67890"


def test_discover_locations_rejects_other_users_account(monkeypatch):
    fake_client = FakeGoogleBusinessProfileClient()
    _use_fake_google_client(monkeypatch, fake_client)
    owner_id = uuid.uuid4()
    account_id = _connect_account(owner_id, fake_client)
    intruder_id = uuid.uuid4()

    with TestClient(app) as client:
        resp = client.get(
            f"/api/v1/gmb/accounts/{account_id}/locations", headers=_auth_header(intruder_id)
        )

    assert resp.status_code == 404


def test_discover_locations_unknown_account_is_404(monkeypatch):
    _use_fake_google_client(monkeypatch, FakeGoogleBusinessProfileClient())
    user_id = uuid.uuid4()
    with TestClient(app) as client:
        resp = client.get(
            f"/api/v1/gmb/accounts/{uuid.uuid4()}/locations", headers=_auth_header(user_id)
        )
    assert resp.status_code == 404


def test_discover_locations_response_never_carries_a_google_account_id_to_bypass_ownership(monkeypatch):
    """A caller cannot use a location/account resource ID string to reach
    another user's data — ownership is always re-checked against the
    authenticated user, never trusted from any client-supplied value."""
    fake_client = FakeGoogleBusinessProfileClient()
    _use_fake_google_client(monkeypatch, fake_client)
    owner_id = uuid.uuid4()
    account_id = _connect_account(owner_id, fake_client)
    with TestClient(app) as client:
        ok = client.get(f"/api/v1/gmb/accounts/{account_id}/locations", headers=_auth_header(owner_id))
    _neutralize_review_sync_for_account(account_id)
    assert ok.status_code == 200
    location_id = ok.json()["data"][0]["id"]

    intruder_id = uuid.uuid4()
    with TestClient(app) as client:
        forbidden = client.post(
            f"/api/v1/gmb/locations/{location_id}/enable", headers=_auth_header(intruder_id)
        )
    assert forbidden.status_code == 404


def test_discover_locations_is_rate_limited(monkeypatch):
    app.dependency_overrides.pop(locations_router.discover_locations_rate_limit, None)
    fake_client = FakeGoogleBusinessProfileClient()
    _use_fake_google_client(monkeypatch, fake_client)
    user_id = uuid.uuid4()
    account_id = _connect_account(user_id, fake_client)

    with TestClient(app) as client:
        responses = [
            client.get(f"/api/v1/gmb/accounts/{account_id}/locations", headers=_auth_header(user_id))
            for _ in range(11)
        ]
    _neutralize_review_sync_for_account(account_id)
    assert responses[-1].status_code == 429
    assert all(r.status_code == 200 for r in responses[:10])


# ----------------------------------------------------------------------
# POST /gmb/locations/{id}/enable, /disable
# ----------------------------------------------------------------------
def test_enable_requires_authentication():
    with TestClient(app) as client:
        resp = client.post(f"/api/v1/gmb/locations/{uuid.uuid4()}/enable")
    assert resp.status_code == 401


def _discover_one_location(user_id: uuid.UUID, fake_client: FakeGoogleBusinessProfileClient, monkeypatch) -> str:
    _use_fake_google_client(monkeypatch, fake_client)
    account_id = _connect_account(user_id, fake_client)
    with TestClient(app) as client:
        resp = client.get(f"/api/v1/gmb/accounts/{account_id}/locations", headers=_auth_header(user_id))
    _neutralize_review_sync_for_account(account_id)
    return resp.json()["data"][0]["id"]


def test_enable_then_disable_over_http(monkeypatch):
    user_id = uuid.uuid4()
    location_id = _discover_one_location(user_id, FakeGoogleBusinessProfileClient(), monkeypatch)

    with TestClient(app) as client:
        enabled = client.post(
            f"/api/v1/gmb/locations/{location_id}/enable", headers=_auth_header(user_id)
        )
        assert enabled.status_code == 200
        assert enabled.json()["data"]["enabled"] is True

        disabled = client.post(
            f"/api/v1/gmb/locations/{location_id}/disable", headers=_auth_header(user_id)
        )
        assert disabled.status_code == 200
        assert disabled.json()["data"]["enabled"] is False


def test_enable_rejects_other_users_location(monkeypatch):
    owner_id = uuid.uuid4()
    location_id = _discover_one_location(owner_id, FakeGoogleBusinessProfileClient(), monkeypatch)
    intruder_id = uuid.uuid4()

    with TestClient(app) as client:
        resp = client.post(
            f"/api/v1/gmb/locations/{location_id}/enable", headers=_auth_header(intruder_id)
        )
    assert resp.status_code == 404


def test_disable_rejects_other_users_location(monkeypatch):
    owner_id = uuid.uuid4()
    location_id = _discover_one_location(owner_id, FakeGoogleBusinessProfileClient(), monkeypatch)
    intruder_id = uuid.uuid4()

    with TestClient(app) as client:
        resp = client.post(
            f"/api/v1/gmb/locations/{location_id}/disable", headers=_auth_header(intruder_id)
        )
    assert resp.status_code == 404


def test_enable_invalid_location_id_is_404():
    user_id = uuid.uuid4()
    with TestClient(app) as client:
        resp = client.post(f"/api/v1/gmb/locations/{uuid.uuid4()}/enable", headers=_auth_header(user_id))
    assert resp.status_code == 404


def test_enable_is_rate_limited(monkeypatch):
    user_id = uuid.uuid4()
    location_id = _discover_one_location(user_id, FakeGoogleBusinessProfileClient(), monkeypatch)
    app.dependency_overrides.pop(locations_router.enable_location_rate_limit, None)

    with TestClient(app) as client:
        responses = [
            client.post(f"/api/v1/gmb/locations/{location_id}/enable", headers=_auth_header(user_id))
            for _ in range(31)
        ]
    assert responses[-1].status_code == 429
    assert all(r.status_code == 200 for r in responses[:30])


def test_response_never_carries_token_values(monkeypatch):
    user_id = uuid.uuid4()
    location_id = _discover_one_location(user_id, FakeGoogleBusinessProfileClient(), monkeypatch)
    with TestClient(app) as client:
        resp = client.post(f"/api/v1/gmb/locations/{location_id}/enable", headers=_auth_header(user_id))
    body = resp.text
    assert "access_token" not in body
    assert "refresh_token" not in body
    assert "fake-access-token" not in body


# ----------------------------------------------------------------------
# GMB-2: enable triggers initial profile sync; response exposes only
# domain-approved normalized fields, never raw Google structures/tokens.
# ----------------------------------------------------------------------
def test_enable_response_includes_normalized_profile_fields(monkeypatch):
    user_id = uuid.uuid4()
    location_id = _discover_one_location(user_id, FakeGoogleBusinessProfileClient(), monkeypatch)
    with TestClient(app) as client:
        resp = client.post(f"/api/v1/gmb/locations/{location_id}/enable", headers=_auth_header(user_id))

    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["phone_number"] == "+1 555-0100"
    assert data["website_uri"] == "https://fake-location.example.com"
    assert data["primary_category_name"] == "Restaurant"
    assert data["business_status"] == "OPEN"
    assert data["place_id"] == "ChIJfake12345"
    assert data["profile_sync_status"] == "OK"
    assert data["profile_sync_error"] is None
    assert data["last_profile_synced_at"] is not None
    assert data["regular_hours"]["periods"][0]["openDay"] == "MONDAY"


def test_enable_response_never_exposes_raw_google_account_resource(monkeypatch):
    """Same existing GMB-1 ownership-safety invariant, re-verified against
    the now-larger response payload — `google_account_resource` (the
    Business Profile account, distinct from the location) must still
    never appear."""
    user_id = uuid.uuid4()
    location_id = _discover_one_location(user_id, FakeGoogleBusinessProfileClient(), monkeypatch)
    with TestClient(app) as client:
        resp = client.post(f"/api/v1/gmb/locations/{location_id}/enable", headers=_auth_header(user_id))
    assert "google_account_resource" not in resp.json()["data"]


def test_discover_response_shows_pending_profile_sync_before_enable(monkeypatch):
    fake_client = FakeGoogleBusinessProfileClient()
    _use_fake_google_client(monkeypatch, fake_client)
    user_id = uuid.uuid4()
    account_id = _connect_account(user_id, fake_client)
    with TestClient(app) as client:
        resp = client.get(f"/api/v1/gmb/accounts/{account_id}/locations", headers=_auth_header(user_id))
    _neutralize_review_sync_for_account(account_id)

    data = resp.json()["data"][0]
    assert data["profile_sync_status"] == "PENDING"
    assert data["last_profile_synced_at"] is None
    assert data["phone_number"] is None


# ----------------------------------------------------------------------
# GMB-2 compliance: expired Business Profile API Content must never be
# returned as current over HTTP — see `GmbLocation`'s module docstring and
# `GmbLocationRepository._apply_content_expiry`.
# ----------------------------------------------------------------------
def _expire_location_content_in_db(location_id: str) -> None:
    async def _impl() -> None:
        async with database.session_scope() as session:
            await session.execute(
                update(GmbLocation)
                .where(GmbLocation.id == uuid.UUID(location_id))
                .values(google_content_expires_at=datetime(2000, 1, 1, tzinfo=timezone.utc))
            )
            await session.commit()
        await database.dispose()

    asyncio.run(_impl())


def test_expired_profile_fields_are_not_returned_as_current(monkeypatch):
    user_id = uuid.uuid4()
    location_id = _discover_one_location(user_id, FakeGoogleBusinessProfileClient(), monkeypatch)
    with TestClient(app) as client:
        client.post(f"/api/v1/gmb/locations/{location_id}/enable", headers=_auth_header(user_id))
    _expire_location_content_in_db(location_id)

    with TestClient(app) as client:
        resp = client.post(f"/api/v1/gmb/locations/{location_id}/disable", headers=_auth_header(user_id))

    assert resp.status_code == 200, resp.text  # schema must accept a NULL google_location_resource
    data = resp.json()["data"]
    assert data["profile_sync_status"] == "EXPIRED"
    assert data["phone_number"] is None
    assert data["website_uri"] is None
    assert data["primary_category_name"] is None
    assert data["business_status"] is None
    assert data["place_id"] is None
    assert data["display_name"] is None
    assert data["address"] is None


def test_expired_resource_identifiers_are_not_exposed(monkeypatch):
    user_id = uuid.uuid4()
    location_id = _discover_one_location(user_id, FakeGoogleBusinessProfileClient(), monkeypatch)
    with TestClient(app) as client:
        client.post(f"/api/v1/gmb/locations/{location_id}/enable", headers=_auth_header(user_id))
    _expire_location_content_in_db(location_id)

    with TestClient(app) as client:
        resp = client.post(f"/api/v1/gmb/locations/{location_id}/disable", headers=_auth_header(user_id))

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["google_location_resource"] is None
    assert "google_account_resource" not in resp.json()["data"]


def test_expired_content_response_never_carries_token_values(monkeypatch):
    user_id = uuid.uuid4()
    location_id = _discover_one_location(user_id, FakeGoogleBusinessProfileClient(), monkeypatch)
    with TestClient(app) as client:
        client.post(f"/api/v1/gmb/locations/{location_id}/enable", headers=_auth_header(user_id))
    _expire_location_content_in_db(location_id)

    with TestClient(app) as client:
        resp = client.post(f"/api/v1/gmb/locations/{location_id}/disable", headers=_auth_header(user_id))

    body = resp.text
    assert "access_token" not in body
    assert "refresh_token" not in body
    assert "fake-access-token" not in body
