"""AI-1: `GET|PUT /api/v1/internal/review/ai/providers`.

Real HTTP via `TestClient`, real committed `ai_provider_configs` rows
(own `asyncio.run` loop, dispose before opening the client, wipe the
table around each test) — same posture as `test_internal_business_context_api.py`.

Covers the shared-credential gate, atomic whole-chain replace, the
determinism rules (unique provider / unique priority / known provider /
non-empty model), and the hard rule that an API key can never be written
or read back through this endpoint.
"""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.ai_provider_config import AIProviderConfig

_BASE = "/api/v1/internal/review/ai/providers"


def _admin_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {get_settings().admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": "super-admin-1",
    }


@pytest.fixture(autouse=True)
def _wipe_configs():
    async def _wipe():
        async with database.session_scope() as session:
            await session.execute(AIProviderConfig.__table__.delete())
        await database.dispose()

    asyncio.run(_wipe())
    yield
    asyncio.run(_wipe())


def _chain(*entries) -> dict:
    return {"providers": list(entries)}


def _e(provider, priority, *, model="m-1", enabled=True) -> dict:
    return {"provider": provider, "model": model, "enabled": enabled, "priority": priority}


# ----------------------------------------------------------------------
# Auth gate
# ----------------------------------------------------------------------
def test_requires_admin_service_credential():
    with TestClient(app) as client:
        assert client.get(_BASE).status_code == 401
        assert client.put(_BASE, json=_chain()).status_code == 401
        assert client.get(
            _BASE, headers={**_admin_headers(), "Authorization": "Bearer wrong"}
        ).status_code == 401


# ----------------------------------------------------------------------
# Happy path
# ----------------------------------------------------------------------
def test_put_then_get_roundtrips_priority_ordered():
    with TestClient(app) as client:
        put = client.put(
            _BASE,
            json=_chain(
                _e("GEMINI", 1, model="gemini-2.0-flash"),
                _e("openai", 0, model="gpt-5-mini"),  # lowercase accepted, normalised
                _e("XAI", 2, model="grok-3", enabled=False),
            ),
            headers=_admin_headers(),
        )
        assert put.status_code == 200, put.text
        got = client.get(_BASE, headers=_admin_headers())
        assert got.status_code == 200
        rows = got.json()["data"]["providers"]
        assert [r["provider"] for r in rows] == ["OPENAI", "GEMINI", "XAI"]
        assert [r["priority"] for r in rows] == [0, 1, 2]
        assert rows[2]["enabled"] is False
        assert all(r["id"] for r in rows)


def test_put_replaces_the_whole_chain_atomically():
    with TestClient(app) as client:
        client.put(_BASE, json=_chain(_e("OPENAI", 0), _e("GEMINI", 1)), headers=_admin_headers())
        client.put(_BASE, json=_chain(_e("XAI", 0, model="grok-3")), headers=_admin_headers())
        rows = client.get(_BASE, headers=_admin_headers()).json()["data"]["providers"]
        assert [r["provider"] for r in rows] == ["XAI"]


# ----------------------------------------------------------------------
# Determinism / validation rules
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad",
    [
        _chain(_e("OPENAI", 0), _e("GEMINI", 0)),          # duplicate priority
        _chain(_e("OPENAI", 0), _e("OPENAI", 1)),          # duplicate provider
        _chain(_e("MISTRAL", 0)),                          # unknown provider
        _chain(_e("OPENAI", -1)),                          # negative priority
        _chain({"provider": "OPENAI", "model": "", "priority": 0}),  # empty model
    ],
)
def test_invalid_chain_is_rejected_and_persists_nothing(bad):
    with TestClient(app) as client:
        resp = client.put(_BASE, json=bad, headers=_admin_headers())
        assert resp.status_code == 422, resp.text
        rows = client.get(_BASE, headers=_admin_headers()).json()["data"]["providers"]
        assert rows == []


# ----------------------------------------------------------------------
# Secrets never cross this boundary
# ----------------------------------------------------------------------
def test_api_key_in_payload_is_rejected():
    with TestClient(app) as client:
        resp = client.put(
            _BASE,
            json=_chain({**_e("OPENAI", 0), "api_key": "sk-should-not-be-here"}),
            headers=_admin_headers(),
        )
        assert resp.status_code == 422, resp.text


def test_response_never_carries_a_key_field():
    with TestClient(app) as client:
        client.put(_BASE, json=_chain(_e("OPENAI", 0), _e("GEMINI", 1)), headers=_admin_headers())
        raw = json.dumps(client.get(_BASE, headers=_admin_headers()).json())
    for banned in ("api_key", "apikey", "secret", "token"):
        assert banned not in raw.lower()
