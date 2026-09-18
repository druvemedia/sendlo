"""AI-COMMON-3: GMB's own env-only provider-selection bridge.

IMPORTANT SEAM (see docs/AI_COMMON_ARCHITECTURE_AUDIT.md §9 and
docs/AI_COMMON_IMPLEMENTATION_PLAN.md's AI-COMMON-3/AI-COMMON-5 sections):
AI-COMMON-5 owns cross-service provider-configuration reading. This phase
deliberately does NOT build a persistent, admin-API-backed provider chain
for GMB — no `gmb_ai_provider_configs` table, no second source of truth,
no cross-service config read yet. GMB starts exactly where review-service
itself started before AI-1: a single provider named by one env var
(`GMB_REPLY_AI_PROVIDER`), resolved here into a `sendlo_ai.ProviderConfigEntry`
and handed to the exact same common `sendlo_ai.build_router` /
`has_usable_provider` functions review-service's own
`app/services/ai/provider_factory.py` delegates to post-AI-COMMON-2.

This module IS the temporary seam AI-COMMON-5 is expected to widen (e.g.
into a cached read of review-service's existing admin-managed chain) —
nothing above this module (the generator, prompts, validation,
persistence) needs to change when that happens; only this file's internals
would.
"""

from __future__ import annotations

from app.core.config import Settings
from sendlo_ai import ProviderConfigEntry, ProviderRouter
from sendlo_ai import build_router as _build_router
from sendlo_ai import has_usable_provider as _has_usable_provider

_KNOWN_PROVIDERS = ("OPENAI", "GEMINI", "XAI")


def api_key_for(settings: Settings, provider: str) -> str:
    return {
        "OPENAI": settings.gmb_openai_api_key,
        "GEMINI": settings.gmb_gemini_api_key,
        "XAI": settings.gmb_xai_api_key,
    }.get(provider, "")


def _entry(settings: Settings) -> ProviderConfigEntry | None:
    """The single named provider, if any — GMB has no DB-backed priority
    chain yet (see module docstring)."""
    provider = settings.gmb_reply_ai_provider.strip().upper()
    if provider not in _KNOWN_PROVIDERS:
        return None
    return ProviderConfigEntry(
        provider=provider,
        model=settings.gmb_reply_ai_model,
        enabled=True,
        priority=0,
        api_key=api_key_for(settings, provider).strip(),
    )


def has_usable_provider(settings: Settings) -> bool:
    """True iff `GMB_REPLY_AI_PROVIDER` names a real provider AND its
    matching `GMB_*_API_KEY` is set. Pure — zero network calls. Used by
    `/health` and generator selection."""
    entry = _entry(settings)
    return entry is not None and _has_usable_provider([entry])


def build_router(
    settings: Settings, *, per_provider_seconds: float, chain_seconds: float
) -> ProviderRouter:
    entry = _entry(settings)
    entries = [entry] if entry is not None else []
    return _build_router(
        entries, per_provider_seconds=per_provider_seconds, chain_seconds=chain_seconds
    )
