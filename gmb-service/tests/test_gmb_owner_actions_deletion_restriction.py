"""H1 / M-1 (2026-11-25): every gmb-service user route that publishes, updates
or deletes on Google, syncs from it, or creates or changes user-owned records
refuses a restricted account — locked by a manual admin hard delete, deleted
and kept in the snapshot by auth-service's tombstone, or with an open
self-service deletion request — with 403 `ACCOUNT_RESTRICTED`, and fails closed
(503) while restriction state is unknown. Disconnect, disable, consent revoke,
pause, discard, unschedule, skip and fix reject/cancel stay available.

Before this only connect/callback, location discovery and enabling, and the
automation settings were gated; a pre-lock token could still publish posts and
replies, upload or delete photos and trigger syncs on a location that was
ALREADY enabled, until the gmb step revoked the grant, and create rows on the
D6-retained locations afterwards.

`test_every_user_write_route_is_classified` pins the inventory: a new write
route can't be added ungated by accident. The gate is the REAL
`AccountRestrictionGate` (enabled, `refresh_after_seconds=0`, in-memory
snapshot fetcher in auth-service's role); Google is
`FakeGoogleBusinessProfileClient`, whose call counters are all checked.
"""

from __future__ import annotations

import asyncio
import importlib
import pkgutil
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.api.deps as deps
import app.api.v1 as v1
import app.core.account_restriction as account_restriction
from app.core.config import get_settings
from app.main import app
from app.models.account_restriction_snapshot import account_restriction_snapshot
from app.models.gmb_location import GmbLocation
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.account_restrictions import AccountRestrictionGate
from sendlo_shared.redis import RedisClient
from sendlo_shared.security import create_access_token
from tests.fake_google_client import FakeGoogleBusinessProfileClient

#: Non-GET user routes left open — they only stop, withdraw or clean up.
OPEN_WRITES = {
    ("POST", "/api/v1/gmb/accounts/{account_id}/disconnect"): "revokes the Google connection",
    ("POST", "/api/v1/gmb/locations/{location_id}/disable"): "stops automation for a location",
    ("POST", "/api/v1/gmb/locations/{location_id}/automation/consent/revoke"): "withdraws consent",
    ("POST", "/api/v1/gmb/locations/{location_id}/automation/posts/consent/revoke"): "withdraws consent",
    ("POST", "/api/v1/gmb/audit-schedules/{schedule_id}/pause"): "stops scheduled audits",
    ("POST", "/api/v1/gmb/post-series/{series_id}/pause"): "stops a post series",
    ("POST", "/api/v1/gmb/post-series/{series_id}/occurrences/{occurrence_id}/skip"): "skips a scheduled post",
    ("POST", "/api/v1/gmb/posts/{post_id}/discard"): "discards a draft (local only)",
    ("DELETE", "/api/v1/gmb/posts/{post_id}/schedule"): "unschedules a post",
    ("POST", "/api/v1/gmb/fixes/{fix_id}/reject"): "rejects a proposed fix",
    ("POST", "/api/v1/gmb/fixes/{fix_id}/cancel"): "cancels a proposed fix",
}

#: Everything else that isn't a GET is gated (connect through the OAuth service, the rest by route dependency).
GATED = [
    ("PATCH", "/api/v1/gmb/actions/{action_id}"),
    ("POST", "/api/v1/gmb/actions/{action_id}/fixes"),
    ("PUT", "/api/v1/gmb/audit-schedules/{schedule_id}"),
    ("DELETE", "/api/v1/gmb/audit-schedules/{schedule_id}"),
    ("POST", "/api/v1/gmb/audit-schedules/{schedule_id}/resume"),
    ("POST", "/api/v1/gmb/audits"),
    ("PUT", "/api/v1/gmb/fixes/{fix_id}"),
    ("POST", "/api/v1/gmb/fixes/{fix_id}/approve"),
    ("POST", "/api/v1/gmb/fixes/{fix_id}/regenerate"),
    ("POST", "/api/v1/gmb/fixes/{fix_id}/retry"),
    # GMB-AUTOFIX P3.5: services proposals and their approval.
    ("POST", "/api/v1/gmb/actions/{action_id}/services-fixes"),
    ("POST", "/api/v1/gmb/fixes/{fix_id}/approve-services"),
    ("POST", "/api/v1/gmb/locations/{location_id}/audit-schedule"),
    ("PUT", "/api/v1/gmb/locations/{location_id}/automation"),
    ("POST", "/api/v1/gmb/locations/{location_id}/automation/consent"),
    ("PUT", "/api/v1/gmb/locations/{location_id}/automation/posts"),
    ("POST", "/api/v1/gmb/locations/{location_id}/automation/posts/consent"),
    ("PUT", "/api/v1/gmb/locations/{location_id}/context"),
    ("POST", "/api/v1/gmb/locations/{location_id}/enable"),
    ("POST", "/api/v1/gmb/locations/{location_id}/logo"),
    ("DELETE", "/api/v1/gmb/locations/{location_id}/logo"),
    ("POST", "/api/v1/gmb/locations/{location_id}/owner-services"),
    ("POST", "/api/v1/gmb/locations/{location_id}/photos"),
    ("POST", "/api/v1/gmb/locations/{location_id}/photos/sync"),
    ("DELETE", "/api/v1/gmb/locations/{location_id}/photos/{photo_id}"),
    ("DELETE", "/api/v1/gmb/locations/{location_id}/photos/{photo_id}/google"),
    ("POST", "/api/v1/gmb/locations/{location_id}/photos/{photo_id}/retry"),
    ("POST", "/api/v1/gmb/locations/{location_id}/post-series"),
    ("POST", "/api/v1/gmb/locations/{location_id}/posts/generate"),
    ("POST", "/api/v1/gmb/locations/{location_id}/sync"),
    ("POST", "/api/v1/gmb/oauth/connect"),
    ("PATCH", "/api/v1/gmb/owner-services/{owner_service_id}"),
    ("DELETE", "/api/v1/gmb/owner-services/{owner_service_id}"),
    ("PUT", "/api/v1/gmb/post-series/{series_id}"),
    ("DELETE", "/api/v1/gmb/post-series/{series_id}"),
    ("POST", "/api/v1/gmb/post-series/{series_id}/resume"),
    ("PUT", "/api/v1/gmb/posts/{post_id}"),
    ("POST", "/api/v1/gmb/posts/{post_id}/approve"),
    ("DELETE", "/api/v1/gmb/posts/{post_id}/google"),
    ("POST", "/api/v1/gmb/posts/{post_id}/google-update"),
    ("POST", "/api/v1/gmb/posts/{post_id}/mark-not-published"),
    ("POST", "/api/v1/gmb/posts/{post_id}/publish"),
    ("POST", "/api/v1/gmb/posts/{post_id}/restore"),
    ("POST", "/api/v1/gmb/posts/{post_id}/schedule"),
    ("PUT", "/api/v1/gmb/posts/{post_id}/schedule"),
    ("POST", "/api/v1/gmb/posts/{post_id}/verify-publication"),
    ("POST", "/api/v1/gmb/reviews/{review_id}/reply"),
    ("PUT", "/api/v1/gmb/reviews/{review_id}/reply"),
    ("POST", "/api/v1/gmb/reviews/{review_id}/reply/approve"),
    ("POST", "/api/v1/gmb/reviews/{review_id}/reply/publish"),
    ("POST", "/api/v1/gmb/reviews/{review_id}/reply/regenerate"),
]
HOW_RESTRICTED = ["locked-by-hard-delete", "deleted-tombstoned", "self-service-request-open"]
_FAR_FUTURE = datetime(2999, 1, 1, tzinfo=timezone.utc)


# ----------------------------------------------------------------------------------------------- fixtures
class Snapshot:
    def __init__(self) -> None:
        self.restricted: set[str] | None = set()

    async def fetch(self) -> dict:
        if self.restricted is None:
            raise ConnectionError("auth-service unreachable")
        return {"user_ids": sorted(self.restricted), "server_time": datetime.now(timezone.utc).isoformat()}


@asynccontextmanager
async def _no_table():
    raise RuntimeError("snapshot table deliberately unavailable in this test")
    yield  # pragma: no cover


def _rate_limits() -> list:
    """Every `*_rate_limit` dependency on gmb-service's user routes (per caller IP, 60 s windows): switched off so
    the only thing that can refuse a request here is the restriction check, and this file spends no quota of any
    other test."""
    found = []
    for info in pkgutil.iter_modules(v1.__path__):
        module = importlib.import_module(f"{v1.__name__}.{info.name}")
        found += [getattr(module, name) for name in dir(module) if name.endswith("_rate_limit")]
    return found


@pytest.fixture
def api(monkeypatch):
    snap = Snapshot()
    gate = AccountRestrictionGate(table=account_restriction_snapshot, session_factory=_no_table,
                                  fetch_snapshot=snap.fetch, enabled=True,
                                  refresh_after_seconds=0.0, max_staleness_seconds=0.0)
    monkeypatch.setattr(account_restriction, "restriction_gate", gate)
    google = FakeGoogleBusinessProfileClient()
    monkeypatch.setattr(deps, "google_client", google)
    monkeypatch.setattr(deps, "redis_client", RedisClient(get_settings().redis_url))
    limits = _rate_limits()
    for limit in limits:
        app.dependency_overrides[limit] = lambda: None
    with TestClient(app, follow_redirects=False) as client:
        yield client, snap, google
    for limit in limits:
        app.dependency_overrides.pop(limit, None)


def _token(user_id: uuid.UUID) -> dict[str, str]:
    s = get_settings()
    token = create_access_token(subject=str(user_id), secret_key=s.jwt_secret_key, algorithm=s.jwt_algorithm,
                                session_id=str(uuid.uuid4()), issuer=s.jwt_issuer, audience=s.jwt_audience)
    return {"Authorization": f"Bearer {token}"}


def _call(client, method: str, path: str, user_id: uuid.UUID, ids: dict[str, str] | None = None):
    ids = ids or {}
    concrete = re.sub(r"\{([^}]+)\}", lambda m: ids.get(m.group(1), str(uuid.uuid4())), path)
    return client.request(method, concrete, headers=_token(user_id), json={})


def _code(response) -> str | None:
    try:
        errors = response.json().get("errors") or []
    except ValueError:
        return None
    return errors[0].get("code") if errors else None


def _google_calls(google: FakeGoogleBusinessProfileClient) -> int:
    return sum(v for k, v in vars(google).items() if k.endswith("_calls") and isinstance(v, int))


def _run(coro_fn):
    """Run `coro_fn(session)` on its OWN engine and event loop (the app's pooled connections belong to the
    TestClient's loop), committing at the end."""
    async def run():
        engine = create_async_engine(get_settings().database_url)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                result = await coro_fn(session)
                await session.commit()
                return result
        finally:
            await engine.dispose()
    return asyncio.run(run())


# ----------------------------------------------------------------------------------------------- inventory
def test_every_user_write_route_is_classified():
    writes = {(m.upper(), p) for p, ops in app.openapi()["paths"].items() for m in ops
              if m.upper() != "GET" and "/internal" not in p}
    assert writes == set(GATED) | set(OPEN_WRITES), {
        "unclassified": sorted(writes - set(GATED) - set(OPEN_WRITES)),
        "listed_but_not_served": sorted((set(GATED) | set(OPEN_WRITES)) - writes),
    }
    assert not set(GATED) & set(OPEN_WRITES)


# ----------------------------------------------------------------------------------------------- behaviour
@pytest.mark.parametrize("method, path", GATED)
def test_a_gated_route_refuses_a_restricted_account_and_fails_closed_when_state_is_unknown(api, method, path):
    client, snap, google = api
    user_id = uuid.uuid4()

    snap.restricted = {str(user_id)}
    refused = _call(client, method, path, user_id)
    assert refused.status_code == 403 and _code(refused) == "ACCOUNT_RESTRICTED", (method, path, refused.text)

    snap.restricted = None
    unknown = _call(client, method, path, user_id)
    assert unknown.status_code == 503 and _code(unknown) == "TEMPORARILY_UNAVAILABLE", (method, path, unknown.text)
    assert _google_calls(google) == 0

    snap.restricted = {str(uuid.uuid4())}  # someone else: whatever the route answers, it isn't the restriction check
    allowed = _call(client, method, path, user_id)
    assert _code(allowed) not in ("ACCOUNT_RESTRICTED", "TEMPORARILY_UNAVAILABLE"), (method, path, allowed.text)


def test_read_and_cleanup_routes_stay_open_for_a_restricted_account(api):
    client, snap, _ = api
    user_id = uuid.uuid4()
    snap.restricted = {str(user_id)}
    reads = {(m.upper(), p) for p, ops in app.openapi()["paths"].items() for m in ops
             if m.upper() == "GET" and "/internal" not in p and p not in (
                 "/api/v1/gmb/accounts/{account_id}/locations",  # discovery calls Google: gated (H1.3)
                 "/api/v1/gmb/locations/{location_id}/services-fix/options",  # reads Google: gated (P3.5)
                 "/api/v1/gmb/oauth/callback")}  # no JWT; gated on the state's owner (H1.3)
    for method, path in sorted(reads | set(OPEN_WRITES)):
        response = _call(client, method, path, user_id)
        assert _code(response) not in ("ACCOUNT_RESTRICTED", "TEMPORARILY_UNAVAILABLE"), (method, path, response.text)


# ------------------------------------------------------------------- an ALREADY enabled location can't bypass it
def _connected_enabled_location(client, user_id: uuid.UUID, google: FakeGoogleBusinessProfileClient) -> tuple[str, str]:
    """Connect + discover + enable over the real API while the account is still active (before the lock)."""
    async def connect(session) -> str:
        service = GmbOAuthService(settings=get_settings(), oauth_state_repo=OAuthStateRepository(session),
                                  gmb_account_repo=GmbAccountRepository(session), google_client=google)
        url = await service.create_connect_request(user_id=user_id)
        account = await service.handle_callback(code="auth-code", state=url.split("state=")[1].split("&")[0])
        return str(account.id)

    account_id = _run(connect)
    discovered = client.get(f"/api/v1/gmb/accounts/{account_id}/locations", headers=_token(user_id))
    assert discovered.status_code == 200, discovered.text
    location_id = discovered.json()["data"][0]["id"]
    enabled = client.post(f"/api/v1/gmb/locations/{location_id}/enable", headers=_token(user_id))
    assert enabled.status_code == 200, enabled.text

    async def neutralize(session):  # keep other tests' table-wide review-sync sweep away from this row
        await session.execute(update(GmbLocation).where(GmbLocation.id == uuid.UUID(location_id))
                              .values(next_review_sync_at=_FAR_FUTURE))

    _run(neutralize)
    return account_id, location_id


def _location_rows(location_id: str) -> dict[str, int]:
    """Row count of every gmb table that belongs to a location."""
    async def count(session):
        tables = [r[0] for r in await session.execute(text(
            "SELECT table_name FROM information_schema.columns "
            "WHERE table_schema = 'gmb' AND column_name = 'gmb_location_id'"))]
        return {t: await session.scalar(text(f'SELECT count(*) FROM gmb."{t}" WHERE gmb_location_id = :l'),
                                        {"l": location_id}) for t in tables}
    return _run(count)


def _remove(user_id: uuid.UUID) -> None:
    async def remove(session):
        """Everything this test committed for `user_id`, children first (several location FKs are NO ACTION)."""
        u = {"u": str(user_id)}
        locations = ("SELECT l.id FROM gmb.gmb_locations l JOIN gmb.gmb_accounts a ON a.id = l.gmb_account_id "
                     "WHERE a.user_id = :u")
        for table in ("gmb_automation_settings", "gmb_reply_automation_consents", "gmb_post_automation_consents",
                      "gmb_business_context", "gmb_reviews"):
            await session.execute(text(f"DELETE FROM gmb.{table} WHERE gmb_location_id IN ({locations})"), u)
        await session.execute(text(f"DELETE FROM gmb.gmb_locations WHERE id IN ({locations})"), u)
        await session.execute(text("DELETE FROM gmb.gmb_accounts WHERE user_id = :u"), u)
        await session.execute(text("DELETE FROM gmb.oauth_states WHERE user_id = :u"), u)
    _run(remove)


@pytest.mark.parametrize("how", HOW_RESTRICTED)
def test_an_already_enabled_location_gives_a_restricted_owner_no_way_around_the_gate(api, how):
    client, snap, google = api
    user_id = uuid.uuid4()
    try:
        account_id, location_id = _connected_enabled_location(client, user_id, google)
        rows_before, calls_before = _location_rows(location_id), _google_calls(google)

        snap.restricted = {str(user_id)}  # locked / deleted (tombstone) / request opened — after enabling
        location_routes = [(m, p) for m, p in GATED if "{location_id}" in p]
        assert len(location_routes) >= 15
        for method, path in location_routes:
            response = _call(client, method, path, user_id, {"location_id": location_id})
            assert response.status_code == 403 and _code(response) == "ACCOUNT_RESTRICTED", (path, response.text)

        assert _google_calls(google) == calls_before  # nothing published, deleted, uploaded or synced on Google
        assert _location_rows(location_id) == rows_before  # no new post, series, photo, schedule, service or context

        snap.restricted = set()  # control: the same location is fully usable for an active owner
        sync = _call(client, "POST", "/api/v1/gmb/locations/{location_id}/sync", user_id, {"location_id": location_id})
        assert _code(sync) not in ("ACCOUNT_RESTRICTED", "TEMPORARILY_UNAVAILABLE"), sync.text
    finally:
        _remove(user_id)
