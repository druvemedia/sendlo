"""AI-1: build a `ProviderRouter` from the DB config chain + env secrets.

A provider is eligible only if it has an enabled `ai_provider_configs` row
AND its environment API key is set. Ineligible providers are skipped with
ZERO network calls. If nothing is eligible, the router is built with an
empty plan list and raises `NO_PROVIDER` on use — the caller preserves the
existing "AI not available" behaviour.
"""

from __future__ import annotations

from app.core.config import Settings
from app.models.ai_provider_config import AIProvider, AIProviderConfig
from app.services.ai.providers.base import ProviderAdapter
from app.services.ai.router import ProviderPlan, ProviderRouter
from sendlo_shared.logging import get_logger

logger = get_logger("review-service.ai_provider_factory")


def api_key_for(settings: Settings, provider: str) -> str:
    return {
        AIProvider.OPENAI.value: settings.review_openai_api_key,
        AIProvider.GEMINI.value: settings.review_gemini_api_key,
        AIProvider.XAI.value: settings.review_xai_api_key,
    }.get(provider, "")


def has_usable_provider(settings: Settings, enabled_configs: list[AIProviderConfig]) -> bool:
    """True iff at least one enabled config row has its env key present.
    Pure — zero network calls. Used by `/health` and generator selection."""
    return any(api_key_for(settings, c.provider).strip() for c in enabled_configs)


def _make_adapter(provider: str, api_key: str) -> ProviderAdapter | None:
    try:
        if provider == AIProvider.OPENAI.value:
            from app.services.ai.providers.openai_adapter import OpenAIAdapter

            return OpenAIAdapter(api_key=api_key)
        if provider == AIProvider.GEMINI.value:
            from app.services.ai.providers.gemini_adapter import GeminiAdapter

            return GeminiAdapter(api_key=api_key)
        if provider == AIProvider.XAI.value:
            from app.services.ai.providers.openai_adapter import XAIAdapter

            return XAIAdapter(api_key=api_key)
    except ImportError as exc:  # optional SDK missing — treat as unavailable
        logger.warning(
            "ai_provider_factory.sdk_missing",
            extra={"provider": provider, "error_type": type(exc).__name__},
        )
        return None
    logger.warning("ai_provider_factory.unknown_provider", extra={"provider": provider})
    return None


def build_router(
    *,
    settings: Settings,
    enabled_configs: list[AIProviderConfig],
    per_provider_seconds: float,
    chain_seconds: float,
) -> ProviderRouter:
    """`enabled_configs` must already be priority-ascending (the repo
    returns them that way)."""
    plans: list[ProviderPlan] = []
    for cfg in enabled_configs:
        key = api_key_for(settings, cfg.provider).strip()
        if not key:
            logger.info(
                "ai_provider_factory.skip_no_key",
                extra={"provider": cfg.provider, "priority": cfg.priority},
            )
            continue
        adapter = _make_adapter(cfg.provider, key)
        if adapter is None:
            continue
        plans.append(ProviderPlan(adapter=adapter, model=cfg.model))
    return ProviderRouter(
        plans=plans,
        per_provider_seconds=per_provider_seconds,
        chain_seconds=chain_seconds,
    )
