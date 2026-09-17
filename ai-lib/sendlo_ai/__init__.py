"""sendlo_ai — provider-neutral AI infrastructure shared by Sendlo backend
microservices.

Extracted from review-service's `app/services/ai/` (AI-1) in AI-COMMON-1.
This package intentionally contains NO domain logic (no prompts, no
grounding/validation rules, no persistence, no DB, no Redis lock, no rate
limiting) — see `docs/AI_COMMON_ARCHITECTURE_AUDIT.md` §3.12/§5/§11 in the
main repo for the shared-vs-domain-specific boundary this package embodies.

Public API:

    from sendlo_ai import (
        AdapterResult, ProviderAdapter,
        OpenAIAdapter, GeminiAdapter, XAIAdapter,
        ProviderPlan, ProviderRouter, RouterResult,
        AIErrorKind, ProviderError, AIOutputRejected,
        ProviderConfigEntry, has_usable_provider, build_router,
    )
"""

from __future__ import annotations

from sendlo_ai.errors import (
    AIErrorKind,
    AIOutputRejected,
    ProviderError,
    is_output_fallback,
    is_provider_skip,
    is_retryable_hint,
    is_terminal,
    is_transport_fallback,
)
from sendlo_ai.provider_config import (
    ProviderConfigEntry,
    build_router,
    has_usable_provider,
)
from sendlo_ai.providers.base import AdapterResult, ProviderAdapter
from sendlo_ai.providers.gemini_adapter import GeminiAdapter
from sendlo_ai.providers.openai_adapter import OpenAIAdapter, XAIAdapter
from sendlo_ai.router import ProviderPlan, ProviderRouter, RouterResult

__all__ = [
    "AIErrorKind",
    "AIOutputRejected",
    "AdapterResult",
    "GeminiAdapter",
    "OpenAIAdapter",
    "ProviderAdapter",
    "ProviderConfigEntry",
    "ProviderError",
    "ProviderPlan",
    "ProviderRouter",
    "RouterResult",
    "XAIAdapter",
    "build_router",
    "has_usable_provider",
    "is_output_fallback",
    "is_provider_skip",
    "is_retryable_hint",
    "is_terminal",
    "is_transport_fallback",
]
