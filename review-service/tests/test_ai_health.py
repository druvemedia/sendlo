"""AI-1: the `/health` `ai_generation` signal.

CONFIGURATION READINESS ONLY — the check must make ZERO network calls and
must never surface an API key. Real HTTP via `TestClient`; real committed
`ai_provider_configs` rows; `app.main.settings` is swapped per test so the
non-`template` DB-backed branch is actually exercised (the test env
defaults `REVIEW_QUESTIONNAIRE_AI_PROVIDER=template`, which is always ready).
"""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.ai_provider_config import AIProviderConfig
from sendlo_shared.redis import RedisClient


@pytest.fixture(autouse=True)
def _fresh_redis(monkeypatch):
    monkeypatch.setattr("app.main.redis_client", RedisClient(get_settings().redis_url))


@pytest.fixture(autouse=True)
def _wipe_configs():
    async def _wipe():
        async with database.session_scope() as session:
            await session.execute(AIProviderConfig.__table__.delete())
        await database.dispose()

    asyncio.run(_wipe())
    yield
    asyncio.run(_wipe())


def _seed(*rows: dict) -> None:
    async def _impl():
        async with database.session_scope() as session:
            session.add_all([AIProviderConfig(**r) for r in rows])
        await database.dispose()

    asyncio.run(_impl())


def _no_template_settings(monkeypatch, **keys):
    base = get_settings()
    fake = base.model_copy(
        update={
            "ai_provider": "none",
            "questionnaire_ai_provider": "none",
            "review_openai_api_key": keys.get("openai", ""),
            "review_gemini_api_key": keys.get("gemini", ""),
            "review_xai_api_key": keys.get("xai", ""),
        }
    )
    monkeypatch.setattr("app.main.settings", fake)


def _ai_dep() -> str:
    with TestClient(app) as client:
        body = client.get("/health").json()["data"]
    return body["dependencies"]["ai_generation"], body


# ----------------------------------------------------------------------
def test_template_mode_is_ready_without_any_config():
    # Test env default: REVIEW_QUESTIONNAIRE_AI_PROVIDER=template.
    dep, body = _ai_dep()
    assert dep == "healthy"


def test_no_provider_and_no_template_is_not_ready(monkeypatch):
    _no_template_settings(monkeypatch)
    dep, body = _ai_dep()
    assert dep == "unhealthy"
    assert body["status"] == "degraded"


def test_enabled_provider_with_key_is_ready(monkeypatch):
    _seed({"provider": "OPENAI", "model": "gpt-5-mini", "enabled": True, "priority": 0})
    _no_template_settings(monkeypatch, openai="sk-live-xxx")
    dep, _ = _ai_dep()
    assert dep == "healthy"


def test_enabled_provider_without_key_is_not_ready(monkeypatch):
    _seed({"provider": "OPENAI", "model": "gpt-5-mini", "enabled": True, "priority": 0})
    _no_template_settings(monkeypatch)  # no keys
    dep, _ = _ai_dep()
    assert dep == "unhealthy"


def test_disabled_provider_with_key_does_not_count(monkeypatch):
    _seed({"provider": "OPENAI", "model": "gpt-5-mini", "enabled": False, "priority": 0})
    _no_template_settings(monkeypatch, openai="sk-live-xxx")
    dep, _ = _ai_dep()
    assert dep == "unhealthy"


def test_one_ready_provider_among_several_is_enough(monkeypatch):
    _seed(
        {"provider": "OPENAI", "model": "gpt-5-mini", "enabled": True, "priority": 0},
        {"provider": "GEMINI", "model": "gemini-2.0-flash", "enabled": True, "priority": 1},
    )
    _no_template_settings(monkeypatch, gemini="AIza-live")  # only gemini keyed
    dep, _ = _ai_dep()
    assert dep == "healthy"


def test_health_body_never_leaks_a_key(monkeypatch):
    _seed({"provider": "OPENAI", "model": "gpt-5-mini", "enabled": True, "priority": 0})
    _no_template_settings(monkeypatch, openai="sk-live-SECRET-VALUE")
    with TestClient(app) as client:
        raw = json.dumps(client.get("/health").json())
    assert "sk-live-SECRET-VALUE" not in raw
    assert "SECRET" not in raw
