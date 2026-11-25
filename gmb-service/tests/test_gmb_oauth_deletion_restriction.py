"""H1.3 (2026-11-24): a restricted account — an open self-service deletion
request, or a manual admin hard delete that locked it (H1.1b) — can neither
START a Google connection (`POST /gmb/oauth/connect`) nor COMPLETE one
(`GET /gmb/oauth/callback`), so no grant can be created, refreshed or
reassigned for an account that is being deleted. Unrestricted owners connect
and reconnect exactly as before.

Real app + real Postgres; Google is `FakeGoogleBusinessProfileClient`. The
gate is the REAL `AccountRestrictionGate`, enabled, fed by an in-memory
snapshot fetcher (auth-service's role) and a session factory that refuses —
so the shared snapshot table other tests rely on is never written, and the
gate's own fail-closed fallback (table unreadable -> authoritative fetch) is
what's exercised.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

import app.api.deps as deps
import app.api.v1.oauth as oauth_router
import app.core.account_restriction as account_restriction
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.account_restriction_snapshot import account_restriction_snapshot
from app.models.gmb_account import GmbAccount
from app.models.oauth_state import OAuthState
from app.repositories.oauth_state_repository import OAuthStateRepository
from sendlo_shared.account_restrictions import AccountRestrictionGate
from sendlo_shared.redis import RedisClient
from sendlo_shared.security import create_access_token
from tests.fake_google_client import FakeGoogleBusinessProfileClient


_USERS: list[uuid.UUID] = []


def _new_user() -> uuid.UUID:
    user_id = uuid.uuid4()
    _USERS.append(user_id)
    return user_id


def _rate_limits() -> list:
    import app.api.v1.automation_settings as automation_router
    import app.api.v1.locations as locations_router
    import app.api.v1.post_automation as post_router

    return [
        oauth_router.connect_rate_limit, oauth_router.callback_rate_limit,
        locations_router.discover_locations_rate_limit, locations_router.enable_location_rate_limit,
        locations_router.disable_location_rate_limit,
        automation_router.grant_consent_rate_limit, automation_router.revoke_consent_rate_limit,
        post_router.post_consent_grant_rate_limit, post_router.post_consent_revoke_rate_limit,
        post_router.post_mode_rate_limit,
    ]


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    fresh_redis = RedisClient(get_settings().redis_url)
    monkeypatch.setattr(deps, "redis_client", fresh_redis)
    monkeypatch.setattr(oauth_router, "redis_client", fresh_redis)
    # Every rate limit on the routes this file calls is per caller IP (one IP for every TestClient) with a 60 s
    # window: left on, this file would spend the quota of whichever test runs next (test_locations_api's own
    # rate-limit tests), and its own tests would depend on how recently they last ran.
    limits = _rate_limits()
    for limit in limits:
        app.dependency_overrides[limit] = lambda: None
    yield
    for limit in limits:
        app.dependency_overrides.pop(limit, None)
    # Leave nothing behind in the shared test database.
    users = list(_USERS)
    _USERS.clear()
    if users:
        async def cleanup(session):
            await session.execute(delete(GmbAccount).where(GmbAccount.user_id.in_(users)))
            await session.execute(delete(OAuthState).where(OAuthState.user_id.in_(users)))
            await session.commit()
        _db(cleanup)


@asynccontextmanager
async def _no_table():
    raise RuntimeError("snapshot table deliberately unavailable in this test")
    yield  # pragma: no cover


def _gate(monkeypatch, restricted: set[str] | None) -> None:
    """Install a real, ENABLED gate. `restricted=None` makes auth-service unreachable -> UNKNOWN."""

    async def fetch() -> dict:
        if restricted is None:
            raise ConnectionError("auth-service unreachable")
        return {"user_ids": sorted(restricted), "server_time": datetime.now(timezone.utc).isoformat()}

    gate = AccountRestrictionGate(table=account_restriction_snapshot, session_factory=_no_table,
                                  fetch_snapshot=fetch, enabled=True)
    monkeypatch.setattr(account_restriction, "restriction_gate", gate)


def _google(monkeypatch, google_user_id: str | None = None) -> FakeGoogleBusinessProfileClient:
    client = FakeGoogleBusinessProfileClient(google_user_id=google_user_id)
    monkeypatch.setattr(deps, "google_client", client)
    return client


def _auth_header(user_id: uuid.UUID) -> dict[str, str]:
    s = get_settings()
    token = create_access_token(subject=str(user_id), secret_key=s.jwt_secret_key, algorithm=s.jwt_algorithm,
                                session_id=str(uuid.uuid4()), issuer=s.jwt_issuer, audience=s.jwt_audience)
    return {"Authorization": f"Bearer {token}"}


def _db(fn):
    async def run():
        try:
            async with database.session_scope() as session:
                return await fn(session)
        finally:
            await database.dispose()
    return asyncio.run(run())


def _state_for(user_id: uuid.UUID) -> str:
    async def create(session):
        record = await OAuthStateRepository(session).create(user_id=user_id, expires_in_minutes=10)
        await session.commit()
        return record.state
    return _db(create)


def _accounts_of(user_id: uuid.UUID) -> list[GmbAccount]:
    return _db(lambda s: _scalars(s, select(GmbAccount).where(GmbAccount.user_id == user_id)))


def _states_of(user_id: uuid.UUID) -> list[OAuthState]:
    return _db(lambda s: _scalars(s, select(OAuthState).where(OAuthState.user_id == user_id)))


async def _scalars(session, stmt):
    return list(await session.scalars(stmt))


def _callback(state: str):
    with TestClient(app, follow_redirects=False) as client:
        return client.get("/api/v1/gmb/oauth/callback", params={"code": "auth-code", "state": state})


# ------------------------------------------------------------------------------------------------------ connect
def test_a_restricted_user_cannot_start_a_google_connection(monkeypatch):
    user_id = _new_user()
    _gate(monkeypatch, {str(user_id)})

    with TestClient(app) as client:
        response = client.post("/api/v1/gmb/oauth/connect", headers=_auth_header(user_id))

    assert response.status_code == 403, response.text
    body = response.json()
    assert body["success"] is False
    assert body["errors"][0]["code"] == "ACCOUNT_RESTRICTED"
    assert _states_of(user_id) == []  # no OAuth state minted


def test_connect_fails_closed_while_restriction_state_is_unknown(monkeypatch):
    user_id = _new_user()
    _gate(monkeypatch, None)

    with TestClient(app) as client:
        response = client.post("/api/v1/gmb/oauth/connect", headers=_auth_header(user_id))

    assert response.status_code == 503
    assert _states_of(user_id) == []


# ----------------------------------------------------------------------------------------------------- callback
def test_a_user_restricted_mid_flow_cannot_complete_the_callback(monkeypatch):
    """The flow was started before the account was locked; Google then redirects back. Nothing may be exchanged
    or stored, and the state is burned so the URL can't be replayed later."""
    user_id = _new_user()
    google = _google(monkeypatch)
    state = _state_for(user_id)  # started while unrestricted
    _gate(monkeypatch, {str(user_id)})

    response = _callback(state)

    assert response.status_code == 302
    assert "gmb=failed" in response.headers["location"]
    assert "reason=account_restricted" in response.headers["location"]
    assert "auth-code" not in response.headers["location"]
    assert google.exchange_calls == 0  # the code was never exchanged: no token obtained
    assert _accounts_of(user_id) == []
    assert "reason=invalid_state" in _callback(state).headers["location"]  # burned


def test_callback_fails_closed_while_restriction_state_is_unknown(monkeypatch):
    user_id = _new_user()
    google = _google(monkeypatch)
    state = _state_for(user_id)
    _gate(monkeypatch, None)

    response = _callback(state)

    assert "reason=temporarily_unavailable" in response.headers["location"]
    assert google.exchange_calls == 0
    assert _accounts_of(user_id) == []


def test_a_restricted_user_cannot_take_over_a_disconnected_account(monkeypatch):
    """`upsert_by_google_user_id` lets any owner reconnect a DISCONNECTED account (unchanged, by design). A
    restricted user must not reach it at all."""
    owner, restricted_user = _new_user(), _new_user()
    google_id = f"g-{uuid.uuid4().hex[:12]}"

    async def seed(session):
        session.add(GmbAccount(user_id=owner, google_user_id=google_id, access_token="", connected=False))
        await session.commit()
    _db(seed)
    google = _google(monkeypatch, google_user_id=google_id)
    state = _state_for(restricted_user)
    _gate(monkeypatch, {str(restricted_user)})

    assert "reason=account_restricted" in _callback(state).headers["location"]

    assert google.exchange_calls == 0
    account = _db(lambda s: s.scalar(select(GmbAccount).where(GmbAccount.google_user_id == google_id)))
    assert account.user_id == owner and account.connected is False


# ------------------------------------------------------------------------------- unrestricted owners unaffected
def test_an_unrestricted_user_connects_and_reconnects_normally_with_enforcement_on(monkeypatch):
    user_id = _new_user()
    google_id = f"g-{uuid.uuid4().hex[:12]}"
    google = _google(monkeypatch, google_user_id=google_id)
    _gate(monkeypatch, {str(uuid.uuid4())})  # someone else is restricted

    with TestClient(app) as client:
        assert client.post("/api/v1/gmb/oauth/connect", headers=_auth_header(user_id)).status_code == 200
    assert "gmb=connected" in _callback(_state_for(user_id)).headers["location"]
    assert "gmb=connected" in _callback(_state_for(user_id)).headers["location"]  # reconnect, same identity

    accounts = _accounts_of(user_id)
    assert len(accounts) == 1 and accounts[0].connected is True and accounts[0].google_user_id == google_id
    assert google.exchange_calls == 2


# ------------------------------------------------------------------ H1 / H-1 (2026-11-24): a pre-lock token
# auth-service keeps a deleted id in the restricted set for the tombstone window
# (`test_a_pre_lock_token_s_user_stays_in_the_snapshot_after_identity_deletion` in auth-service). Here the fetcher
# plays auth-service AFTER the identity was deleted: the id is in the snapshot only through its tombstone. The
# token was minted before the lock and is still cryptographically valid — gmb-service checks only the JWT.
_GATED_ROUTES = [
    ("get", "/api/v1/gmb/accounts/{x}/locations", None),
    ("post", "/api/v1/gmb/locations/{x}/enable", None),
    ("put", "/api/v1/gmb/locations/{x}/automation", {"reply_mode": "AUTO_4_5"}),
    ("post", "/api/v1/gmb/locations/{x}/automation/consent", {}),
    ("put", "/api/v1/gmb/locations/{x}/automation/posts", {"mode": "AUTO_SERIES"}),
    ("post", "/api/v1/gmb/locations/{x}/automation/posts/consent", {}),
]


def _call(client, method: str, path: str, body, headers):
    url = path.format(x=uuid.uuid4())
    return client.request(method.upper(), url, headers=headers, **({"json": body} if body is not None else {}))


def test_a_pre_lock_token_of_a_deleted_user_can_neither_connect_nor_discover_enable_or_consent(monkeypatch):
    deleted = _new_user()
    pre_lock_token = _auth_header(deleted)  # issued before the account was locked; never expires mid-test
    google = _google(monkeypatch)
    state = _state_for(deleted)  # an OAuth flow started before the lock
    _gate(monkeypatch, {str(deleted)})  # after deletion: restricted only through the tombstone

    with TestClient(app, follow_redirects=False) as client:
        connect = client.post("/api/v1/gmb/oauth/connect", headers=pre_lock_token)
        callback = client.get("/api/v1/gmb/oauth/callback", params={"code": "auth-code", "state": state})
        gated = {(m, path): _call(client, m, path, body, pre_lock_token) for m, path, body in _GATED_ROUTES}

    assert connect.status_code == 403 and connect.json()["errors"][0]["code"] == "ACCOUNT_RESTRICTED"
    assert "reason=account_restricted" in callback.headers["location"]
    for route, response in gated.items():
        assert response.status_code == 403, (route, response.status_code, response.text)
        assert response.json()["errors"][0]["code"] == "ACCOUNT_RESTRICTED", route
    assert google.exchange_calls == 0
    assert _accounts_of(deleted) == []  # no account row created, refreshed or reassigned
    assert all(st.used_at is not None for st in _states_of(deleted))  # the pre-lock state was burned, not reusable


def test_location_and_automation_routes_fail_closed_while_restriction_state_is_unknown(monkeypatch):
    user = _new_user()
    _gate(monkeypatch, None)
    with TestClient(app) as client:
        for m, path, body in _GATED_ROUTES:
            assert _call(client, m, path, body, _auth_header(user)).status_code == 503, path


def test_an_unrestricted_user_passes_the_location_and_automation_gates(monkeypatch):
    """The gate lets an active owner through; what follows is the route's own logic (a random id -> 404/409/422),
    never a 403/503 from the restriction check."""
    user = _new_user()
    _gate(monkeypatch, {str(uuid.uuid4())})
    with TestClient(app) as client:
        for m, path, body in _GATED_ROUTES:
            assert _call(client, m, path, body, _auth_header(user)).status_code not in (403, 503), path


def test_revoking_and_disabling_stay_available_to_a_restricted_user(monkeypatch):
    user = _new_user()
    _gate(monkeypatch, {str(user)})
    with TestClient(app) as client:
        for m, path in (("post", "/api/v1/gmb/locations/{x}/disable"),
                        ("post", "/api/v1/gmb/locations/{x}/automation/consent/revoke"),
                        ("post", "/api/v1/gmb/locations/{x}/automation/posts/consent/revoke")):
            assert _call(client, m, path, None, _auth_header(user)).status_code not in (403, 503), path


# ------------------------------------------------------------- H1 / H-2: the enforcement status probe
_STATUS = "/api/v1/internal/account-restrictions/status"


def _admin_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {get_settings().admin_service_credential}",
            "X-Admin-Service-Identity": "admin-service", "X-Admin-User-ID": "super-admin-test"}


def _status(params=None, headers=None):
    with TestClient(app) as client:
        return client.get(_STATUS, params=params or {}, headers=_admin_headers() if headers is None else headers)


def test_the_status_probe_needs_the_admin_service_credential():
    assert _status(headers={}).status_code == 401


def test_the_status_probe_reports_a_missing_setting_as_disabled():
    """`ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED` is unset in this test environment: the module gate is disabled,
    and the probe says so — admin-service's hard delete then refuses to run (never a silent ALLOW)."""
    from app.core.config import Settings

    assert Settings().account_restriction_enforcement_enabled is False  # missing -> disabled
    data = _status({"user_id": str(uuid.uuid4())}).json()["data"]
    assert data["service"] == "gmb-service"
    assert data["enabled"] is False and data["ready"] is False and data["user_state"] is None


def test_the_status_probe_reports_an_enabled_ready_gate_and_one_user_s_state(monkeypatch):
    restricted, other = uuid.uuid4(), uuid.uuid4()
    _gate(monkeypatch, {str(restricted)})
    first = _status({"user_id": str(restricted)}).json()["data"]
    second = _status({"user_id": str(other)}).json()["data"]
    assert first["enabled"] is True and first["ready"] is True and first["user_state"] == "RESTRICTED"
    assert second["user_state"] == "ALLOW"
    assert first["refresh_after_seconds"] == 15.0 and first["max_staleness_seconds"] == 60.0
    assert str(other) not in str(first)  # one user's state only, never the set


def test_the_status_probe_reports_an_unavailable_gate_as_not_ready(monkeypatch):
    _gate(monkeypatch, None)
    data = _status({"user_id": str(uuid.uuid4())}).json()["data"]
    assert data["enabled"] is True and data["ready"] is False and data["user_state"] == "UNKNOWN"
