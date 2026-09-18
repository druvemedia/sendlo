"""AI-COMMON-5: `GET /api/v1/internal/review/ai/providers/effective` — the
read-only peer-service contract GMB (and any future consumer) resolves
its `sendlo_ai.ProviderConfigEntry` chain from.

Real HTTP via `TestClient`, real committed `ai_provider_configs` rows
(own `asyncio.run` loop, dispose before opening the client, wipe the
table around each test) — same posture as `test_ai_provider_config_api.py`.

Gated by the plain peer-service credential (`get_service_caller` — no
`X-Admin-Service-Identity`/`X-Admin-User-ID` headers required, unlike the
admin-only GET/PUT routes this shares a module with), distinct from those
two routes, which remain untouched.
"""

import asyncio

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.ai_provider_config import AIProviderConfig

_ADMIN_BASE = "/api/v1/internal/review/ai/providers"
_EFFECTIVE_BASE = "/api/v1/internal/review/ai/providers/effective"


def _admin_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {get_settings().admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": "super-admin-1",
    }


def _peer_headers() -> dict[str, str]:
    """No X-Admin-* headers — a plain internal peer-service caller (GMB),
    not admin-service."""
    return {"Authorization": f"Bearer {get_settings().admin_service_credential}"}


def _chain(*entries) -> dict:
    return {"providers": list(entries)}


def _e(provider, priority, *, model="m-1", enabled=True) -> dict:
    return {"provider": provider, "model": model, "enabled": enabled, "priority": priority}


@pytest.fixture(autouse=True)
def _wipe_configs():
    async def _wipe():
        async with database.session_scope() as session:
            await session.execute(AIProviderConfig.__table__.delete())
        await database.dispose()

    asyncio.run(_wipe())
    yield
    asyncio.run(_wipe())


# ----------------------------------------------------------------------
# Auth gate
# ----------------------------------------------------------------------
def test_requires_a_credential():
    with TestClient(app) as client:
        assert client.get(_EFFECTIVE_BASE).status_code == 401


def test_rejects_wrong_credential():
    with TestClient(app) as client:
        resp = client.get(_EFFECTIVE_BASE, headers={"Authorization": "Bearer wrong"})
    assert resp.status_code == 401


def test_accepts_plain_peer_credential_without_admin_identity_headers():
    """Unlike the admin GET/PUT routes, this route must NOT require
    X-Admin-Service-Identity / X-Admin-User-ID — GMB is not admin-service
    and has no acting-admin concept for this read."""
    with TestClient(app) as client:
        resp = client.get(_EFFECTIVE_BASE, headers=_peer_headers())
    assert resp.status_code == 200


def test_admin_credential_also_works_since_it_is_the_same_shared_secret():
    with TestClient(app) as client:
        resp = client.get(_EFFECTIVE_BASE, headers=_admin_headers())
    assert resp.status_code == 200


# ----------------------------------------------------------------------
# Effective chain content
# ----------------------------------------------------------------------
def test_returns_enabled_rows_only_priority_ordered():
    with TestClient(app) as client:
        client.put(
            _ADMIN_BASE,
            json=_chain(
                _e("GEMINI", 1, model="gemini-2.0-flash"),
                _e("OPENAI", 0, model="gpt-5-mini"),
                _e("XAI", 2, model="grok-3", enabled=False),
            ),
            headers=_admin_headers(),
        )
        resp = client.get(_EFFECTIVE_BASE, headers=_peer_headers())

    assert resp.status_code == 200
    rows = resp.json()["data"]["providers"]
    assert [r["provider"] for r in rows] == ["OPENAI", "GEMINI"]
    assert [r["priority"] for r in rows] == [0, 1]
    assert all(r["enabled"] is True for r in rows)
    assert rows[0]["model"] == "gpt-5-mini"


def test_empty_chain_when_nothing_configured():
    with TestClient(app) as client:
        resp = client.get(_EFFECTIVE_BASE, headers=_peer_headers())
    assert resp.status_code == 200
    assert resp.json()["data"]["providers"] == []


def test_empty_chain_when_everything_disabled():
    with TestClient(app) as client:
        client.put(
            _ADMIN_BASE, json=_chain(_e("OPENAI", 0, enabled=False)), headers=_admin_headers()
        )
        resp = client.get(_EFFECTIVE_BASE, headers=_peer_headers())
    assert resp.json()["data"]["providers"] == []


def test_response_never_carries_an_id_or_key_field():
    with TestClient(app) as client:
        client.put(_ADMIN_BASE, json=_chain(_e("OPENAI", 0)), headers=_admin_headers())
        resp = client.get(_EFFECTIVE_BASE, headers=_peer_headers())

    row = resp.json()["data"]["providers"][0]
    assert set(row.keys()) == {"provider", "model", "enabled", "priority"}


# ----------------------------------------------------------------------
# The two existing admin routes are unaffected
# ----------------------------------------------------------------------
def test_existing_admin_routes_unchanged():
    with TestClient(app) as client:
        put = client.put(_ADMIN_BASE, json=_chain(_e("OPENAI", 0)), headers=_admin_headers())
        assert put.status_code == 200
        got = client.get(_ADMIN_BASE, headers=_admin_headers())
        assert got.status_code == 200
        assert got.json()["data"]["providers"][0]["id"]  # admin view still has id

        # A plain peer credential (no admin identity headers) must NOT be
        # accepted on the admin-only routes.
        assert client.get(_ADMIN_BASE, headers=_peer_headers()).status_code == 401
