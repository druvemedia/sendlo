"""AI-COMMON-4: GMB's own env-only provider-selection bridge for post
generation.

This deliberately mirrors `provider_config.py` (AI-COMMON-3) exactly —
same seam shape, same "no DB, no admin API, no second source of truth"
architecture, same reuse of `sendlo_ai.build_router`/`has_usable_provider`
— but reads its OWN settings fields (`gmb_post_ai_provider`/
`gmb_post_ai_model`) rather than `provider_config.py`'s reply-specific
ones. This is the SAME pattern review-service itself uses for its two
independent generation capabilities (`REVIEW_AI_PROVIDER` for reviews,
`REVIEW_QUESTIONNAIRE_AI_PROVIDER` for questionnaires — two settings,
one shared router mechanism).

`provider_config.py` (AI-COMMON-3, already committed/locked) is
deliberately left untouched rather than generalized to take a
provider/model parameter — this keeps AI-COMMON-4 fully self-contained
and independently revertable from the already-shipped AI-COMMON-3, at
the cost of ~15 lines of duplication. Both modules delegate to the exact
same `sendlo_ai` functions, so there is exactly one provider-neutral
implementation regardless.

IMPORTANT SEAM (see docs/AI_COMMON_ARCHITECTURE_AUDIT.md §9): AI-COMMON-5
owns cross-service provider-configuration reading. This phase does not
change that seam's architecture — no DB table, no admin API.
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
    provider = settings.gmb_post_ai_provider.strip().upper()
    if provider not in _KNOWN_PROVIDERS:
        return None
    return ProviderConfigEntry(
        provider=provider,
        model=settings.gmb_post_ai_model,
        enabled=True,
        priority=0,
        api_key=api_key_for(settings, provider).strip(),
    )


def has_usable_provider(settings: Settings) -> bool:
    """True iff `GMB_POST_AI_PROVIDER` names a real provider AND its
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
