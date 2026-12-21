"""H1 / M-A (2026-11-24): review-service's user-authenticated routes that create or
change user-owned records, or trigger an external action, refuse a restricted
account — locked by a manual admin hard delete, deleted and kept in the snapshot
by auth-service's tombstone, or with an open self-service deletion request —
with 403 `ACCOUNT_RESTRICTED`, and fail closed (503) while restriction state is
unknown. Read-only routes and cleanup routes stay available.

Why: a still-valid access token issued before a hard delete's lock could
otherwise recreate rows after this service's deletion step had run, and those
rows would outlive the deleted identity.

`test_every_user_write_route_is_classified` is the inventory: every non-GET
user route this service serves must be either GATED or listed in OPEN_WRITES
with the reason it stays open, so a new write route can't be added ungated by
accident. The real gate is used (enabled, `refresh_after_seconds=0`, in-memory
snapshot fetcher in auth-service's role).
"""

from __future__ import annotations

import asyncio
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

import app.core.account_restriction as account_restriction
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.account_restriction_snapshot import account_restriction_snapshot
from app.models.business import Business
from sendlo_shared.account_restrictions import AccountRestrictionGate
from sendlo_shared.security import create_access_token

#: Routes that must refuse a restricted account.
GATED: list[tuple[str, str]] = [
    ("POST", "/api/v1/review/businesses"),
    ("PATCH", "/api/v1/review/businesses/{business_id}"),
    ("DELETE", "/api/v1/review/businesses/{business_id}"),
    ("POST", "/api/v1/review/businesses/{business_id}/context"),
    ("POST", "/api/v1/review/businesses/{business_id}/context/{version_id}/activate"),
    ("POST", "/api/v1/review/businesses/{business_id}/locations"),
    ("POST", "/api/v1/review/businesses/{business_id}/logo"),
    ("DELETE", "/api/v1/review/businesses/{business_id}/logo"),
    ("PUT", "/api/v1/review/businesses/{business_id}/services"),
    ("POST", "/api/v1/review/businesses/{business_id}/services/{service_id}/questionnaire-drafts"),
    ("POST", "/api/v1/review/businesses/{business_id}/services/{service_id}/questionnaire-drafts/{version_id}/discard"),
    ("POST", "/api/v1/review/businesses/{business_id}/services/{service_id}/questionnaire-drafts/{version_id}/publish"),
    ("POST", "/api/v1/review/businesses/{business_id}/welcome-image"),
    ("DELETE", "/api/v1/review/businesses/{business_id}/welcome-image"),
    ("PATCH", "/api/v1/review/campaigns/{campaign_id}"),
    ("DELETE", "/api/v1/review/campaigns/{campaign_id}"),
    ("POST", "/api/v1/review/campaigns/{campaign_id}/activate"),
    ("PATCH", "/api/v1/review/locations/{location_id}"),
    ("DELETE", "/api/v1/review/locations/{location_id}"),
    ("PUT", "/api/v1/review/locations/{location_id}/google-location"),
    ("POST", "/api/v1/review/locations/{location_id}/campaigns"),
]

#: Non-GET user routes deliberately left open, and why.
OPEN_WRITES: dict[tuple[str, str], str] = {
    ("POST", "/api/v1/review/campaigns/{campaign_id}/deactivate"): "stops collection: the same direction as the deletion's own review-service step",
}

#: Paths outside this contract (not user-JWT routes): the public collector (`/r/{public_token}`) takes no JWT and is already gated by the V1.1 restriction
EXCLUDED_PREFIXES = ("/api/v1/r/",)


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


@pytest.fixture
def api(monkeypatch):
    # Rate limits (e.g. uploads) run before the route's own dependencies; start from a clean local test Redis so a
    # previous run's quota can't answer instead of the restriction check (same as instagram's API tests).
    import redis as sync_redis

    redis_url = get_settings().redis_url
    assert "127.0.0.1" in redis_url or "localhost" in redis_url, "refusing to flush a non-local Redis"
    sync_redis.Redis.from_url(redis_url).flushdb()
    snap = Snapshot()
    gate = AccountRestrictionGate(table=account_restriction_snapshot, session_factory=_no_table,
                                  fetch_snapshot=snap.fetch, enabled=True,
                                  refresh_after_seconds=0.0, max_staleness_seconds=0.0)
    monkeypatch.setattr(account_restriction, "restriction_gate", gate)
    with TestClient(app) as client:
        yield client, snap


def _token(user_id: uuid.UUID) -> dict[str, str]:
    s = get_settings()
    token = create_access_token(subject=str(user_id), secret_key=s.jwt_secret_key, algorithm=s.jwt_algorithm,
                                session_id=str(uuid.uuid4()), issuer=s.jwt_issuer, audience=s.jwt_audience)
    return {"Authorization": f"Bearer {token}"}


def _prepare(user_id: uuid.UUID) -> None:
    """Nothing to set up for this service."""


def _call(client, method: str, path: str, user_id: uuid.UUID):
    _prepare(user_id)
    concrete = re.sub(r"\{[^}]+\}", lambda _: str(uuid.uuid4()), path)
    kwargs = {"json": {}} if method in ("POST", "PUT", "PATCH") else {}
    return client.request(method, concrete, headers=_token(user_id), **kwargs)


def _code(response) -> str | None:
    try:
        errors = response.json().get("errors") or []
    except ValueError:
        return None
    return errors[0].get("code") if errors else None


def _user_routes() -> set[tuple[str, str]]:
    routes = set()
    for path, operations in app.openapi()["paths"].items():
        if path.startswith(EXCLUDED_PREFIXES) or path in ("/health", "/ready", "/metrics") or "/internal" in path:
            continue
        routes.update((method.upper(), path) for method in operations)
    return routes


def test_every_user_write_route_is_classified():
    writes = {route for route in _user_routes() if route[0] != "GET"}
    assert writes == set(GATED) | set(OPEN_WRITES), {
        "unclassified": sorted(writes - set(GATED) - set(OPEN_WRITES)),
        "listed_but_not_served": sorted((set(GATED) | set(OPEN_WRITES)) - writes),
    }
    assert not set(GATED) & set(OPEN_WRITES)


@pytest.mark.parametrize("method, path", GATED)
def test_a_gated_route_refuses_a_restricted_account_and_fails_closed_when_state_is_unknown(api, method, path):
    client, snap = api
    user_id = uuid.uuid4()

    snap.restricted = {str(user_id)}
    refused = _call(client, method, path, user_id)
    assert refused.status_code == 403 and _code(refused) == "ACCOUNT_RESTRICTED", (method, path, refused.text)

    snap.restricted = None
    unknown = _call(client, method, path, user_id)
    assert unknown.status_code == 503 and _code(unknown) == "TEMPORARILY_UNAVAILABLE", (method, path, unknown.text)

    snap.restricted = {str(uuid.uuid4())}  # someone else: the restriction check passes (any other outcome is fine)
    allowed = _call(client, method, path, user_id)
    assert _code(allowed) not in ("ACCOUNT_RESTRICTED", "TEMPORARILY_UNAVAILABLE"), (method, path, allowed.text)


def test_read_and_cleanup_routes_stay_open_for_a_restricted_account(api):
    client, snap = api
    user_id = uuid.uuid4()
    snap.restricted = {str(user_id)}
    open_routes = sorted({r for r in _user_routes() if r[0] == "GET"} | set(OPEN_WRITES))
    assert open_routes
    for method, path in open_routes:
        response = _call(client, method, path, user_id)
        assert _code(response) not in ("ACCOUNT_RESTRICTED", "TEMPORARILY_UNAVAILABLE"), (method, path, response.text)


def test_no_row_is_created_for_a_restricted_account(api):
    client, snap = api
    user_id = uuid.uuid4()
    snap.restricted = {str(user_id)}
    for method, path in GATED:
        assert _call(client, method, path, user_id).status_code == 403

    async def count() -> int:
        try:
            async with database.session_scope() as session:
                return await session.scalar(select(func.count()).select_from(Business).where(Business.user_id == user_id))
        finally:
            await database.dispose()

    assert asyncio.run(count()) == 0
