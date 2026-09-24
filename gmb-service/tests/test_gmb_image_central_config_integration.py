"""GMB-10D.3: REAL cross-service check — Review Service's image-providers
internal API -> GMB `ReviewServiceClient` -> image config cache -> router.
Skipped unless a running review-service (migrated to head, disposable DB) is
given:

    SENDLO_TEST_REVIEW_URL=http://localhost:18013 pytest tests/test_gmb_image_central_config_integration.py

The test writes and then clears the image chain of THAT service — never point
it at a shared or production Review Service.
"""

from __future__ import annotations

import os

import httpx
import pytest

from app.clients.review_service_client import ReviewServiceClient
from app.core.config import get_settings
from app.services.ai.remote_provider_config import RemoteProviderConfigCache, _image_entries_from_raw
from sendlo_ai import IMAGE_MODEL_CATALOG

_URL = os.environ.get("SENDLO_TEST_REVIEW_URL")
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not _URL, reason="set SENDLO_TEST_REVIEW_URL to a disposable review-service to run"),
]

_BASE = "/api/v1/internal/review/ai/image-providers"


def _settings():
    return get_settings().model_copy(update={"review_service_url": _URL, "gmb_openai_api_key": "k-openai",
                                             "gmb_gemini_api_key": "k-gemini"})


def _admin_headers(s):
    return {"Authorization": f"Bearer {s.admin_service_credential}", "X-Admin-Service-Identity": "admin-service",
            "X-Admin-User-ID": "it-admin"}


def _put(s, providers):
    return httpx.put(f"{_URL}{_BASE}", json={"providers": providers}, headers=_admin_headers(s), timeout=10)


async def test_central_image_config_written_in_review_is_read_by_gmb_and_drives_provider_and_model():
    s = _settings()
    openai_model = next(m.model for m in IMAGE_MODEL_CATALOG if m.provider == "OPENAI")
    gemini_model = next(m.model for m in IMAGE_MODEL_CATALOG if m.provider == "GEMINI")
    try:
        assert _put(s, [
            {"provider": "GEMINI", "model": gemini_model, "enabled": True, "priority": 2},
            {"provider": "OPENAI", "model": openai_model, "enabled": True, "priority": 1},
        ]).status_code == 200

        client = ReviewServiceClient(settings=s)
        raw = await client.get_effective_image_providers()
        assert [(r["provider"], r["model"], r["priority"]) for r in raw] == [
            ("OPENAI", openai_model, 1), ("GEMINI", gemini_model, 2)]
        assert set(raw[0]) == {"provider", "model", "enabled", "priority"}  # no id / secret over the wire

        cache = RemoteProviderConfigCache(fetch=client.get_effective_image_providers,
                                          entries_builder=_image_entries_from_raw, ttl_seconds=60,
                                          max_stale_seconds=300, failure_cooldown_seconds=5)
        entries = await cache.get_entries(s)
        assert [(e.provider, e.model, e.api_key) for e in entries] == [
            ("OPENAI", openai_model, "k-openai"), ("GEMINI", gemini_model, "k-gemini")]  # keys are GMB-local

        # Super Admin disables OPENAI in Review -> after the cache window GMB sees only GEMINI.
        assert _put(s, [
            {"provider": "GEMINI", "model": gemini_model, "enabled": True, "priority": 2},
            {"provider": "OPENAI", "model": openai_model, "enabled": False, "priority": 1},
        ]).status_code == 200
        fresh = await ReviewServiceClient(settings=s).get_effective_image_providers()
        assert [r["provider"] for r in fresh] == ["GEMINI"]
    finally:
        _put(s, [])  # leave the disposable service clean
