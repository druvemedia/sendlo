"""AI-1 / AI-COMMON-2: build a `ProviderRouter` from the DB config chain +
env secrets.

A provider is eligible only if it has an enabled `ai_provider_configs` row
AND its environment API key is set. Ineligible providers are skipped with
ZERO network calls. If nothing is eligible, the router is built with an
empty plan list and raises `NO_PROVIDER` on use — the caller preserves the
existing "AI not available" behaviour.

AI-COMMON-2: the provider adapters, the fallback router, and the error
taxonomy now live in `sendlo_ai` (extracted from this service in
AI-COMMON-1 — see `docs/AI_COMMON_ARCHITECTURE_AUDIT.md`). This module is
the review-service-owned bridge: it resolves provider/model/enabled/priority
(from `AIProviderConfig` DB rows, via `AIProviderConfigRepository`) and the
API key (from `Settings`, review-service's own `REVIEW_*_API_KEY` env vars)
into plain `sendlo_ai.ProviderConfigEntry` objects and delegates to
`sendlo_ai.build_router` / `sendlo_ai.has_usable_provider`.

This module's own public function signatures (`api_key_for`,
`has_usable_provider`, `build_router`) are UNCHANGED from AI-1 —
`factory.py` and `app/main.py`'s `/health` check continue to call them
exactly as before; only this module's internals changed. `enabled_configs`
is still expected priority-ascending (the repository returns it that way),
though `sendlo_ai.build_router` re-sorts by `priority` regardless, so this
holds either way.
"""

from __future__ import annotations

from app.core.config import Settings
from app.models.ai_provider_config import AIProvider, AIProviderConfig
from sendlo_ai import ProviderConfigEntry, ProviderRouter
from sendlo_ai import build_router as _build_router
from sendlo_ai import has_usable_provider as _has_usable_provider


def api_key_for(settings: Settings, provider: str) -> str:
    return {
        AIProvider.OPENAI.value: settings.review_openai_api_key,
        AIProvider.GEMINI.value: settings.review_gemini_api_key,
        AIProvider.XAI.value: settings.review_xai_api_key,
    }.get(provider, "")


def _entries(
    settings: Settings, enabled_configs: list[AIProviderConfig]
) -> list[ProviderConfigEntry]:
    return [
        ProviderConfigEntry(
            provider=cfg.provider,
            model=cfg.model,
            enabled=cfg.enabled,
            priority=cfg.priority,
            api_key=api_key_for(settings, cfg.provider).strip(),
        )
        for cfg in enabled_configs
    ]


def has_usable_provider(settings: Settings, enabled_configs: list[AIProviderConfig]) -> bool:
    """True iff at least one enabled config row has its env key present.
    Pure — zero network calls. Used by `/health` and generator selection."""
    return _has_usable_provider(_entries(settings, enabled_configs))


def build_router(
    *,
    settings: Settings,
    enabled_configs: list[AIProviderConfig],
    per_provider_seconds: float,
    chain_seconds: float,
) -> ProviderRouter:
    """`enabled_configs` must already be priority-ascending (the repo
    returns them that way)."""
    return _build_router(
        _entries(settings, enabled_configs),
        per_provider_seconds=per_provider_seconds,
        chain_seconds=chain_seconds,
    )
