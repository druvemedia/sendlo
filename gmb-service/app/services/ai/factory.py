"""AI-COMMON-3/5: selects the GMB review-reply generator implementation.

Three ways to resolve, checked in this order:

  1. `GMB_REPLY_AI_PROVIDER == "template"` -> the deterministic structural
     stub — an explicit dev/CI/offline escape hatch (see
     `providers/template_reply_generator.py`'s docstring), never the
     production configuration source of truth.
  2. `GMB_REPLY_AI_PROVIDER == "none"` -> generation explicitly disabled.
  3. Otherwise (the production default) -> "remote": resolve the
     provider/model/priority chain from Review Service's authoritative
     configuration (`provider_config.py`, AI-COMMON-5) and pair it with
     GMB's own local `GMB_*_API_KEY`. If Review Service's chain has no
     usable (enabled + locally-keyed) provider, or the config read itself
     fails with no cached fallback available, generation is reported
     unavailable — never silently downgraded to `template` or a
     hardcoded chain.

Provider-specific code lives ONLY in `sendlo_ai`. Nothing outside
`app/services/ai/` imports a provider, an adapter, the router, or a model
name. A config-retrieval failure (`ExternalServiceException`, raised by
`provider_config.build_router`/`has_usable_provider` when the shared
cache has nothing to serve) propagates straight out of this factory — it
is a controlled configuration error, not a provider error, and must never
be caught here and reinterpreted as "fall back to template."
"""

from __future__ import annotations

from app.core.config import Settings
from app.services.ai.input import GMBReplyGenerationInput, GMBReplyGenerationResult
from app.services.ai.port import GMBReviewReplyGenerator
from app.services.ai.provider_config import build_router, has_usable_provider
from app.services.ai.router_generator import RouterGMBReplyGenerator


class _UnconfiguredGMBReplyGenerator:
    """A `GMBReviewReplyGenerator` that always fails to generate. Returned
    when no usable provider is configured — so the DI wiring never 500s;
    the service maps the `NotImplementedError` to a clean 502 and persists
    no attempt row."""

    def __init__(self, reason: str) -> None:
        self._reason = reason

    async def generate(self, inputs: GMBReplyGenerationInput) -> GMBReplyGenerationResult:  # noqa: ARG002
        raise NotImplementedError(self._reason)


async def get_reply_generator(settings: Settings) -> GMBReviewReplyGenerator:
    if settings.gmb_reply_ai_provider == "template":
        from app.services.ai.providers.template_reply_generator import TemplateGMBReplyGenerator

        return TemplateGMBReplyGenerator()

    if settings.gmb_reply_ai_provider == "none":
        return _UnconfiguredGMBReplyGenerator(
            "AI reply generation is not configured (GMB_REPLY_AI_PROVIDER=none)."
        )

    if await has_usable_provider(settings):
        router = await build_router(
            settings,
            per_provider_seconds=settings.gmb_reply_ai_provider_timeout_seconds,
            chain_seconds=settings.gmb_reply_ai_chain_timeout_seconds,
        )
        return RouterGMBReplyGenerator(
            router=router, max_output_tokens=settings.gmb_reply_ai_max_output_tokens
        )

    return _UnconfiguredGMBReplyGenerator(
        "AI reply generation has no usable provider — Review Service's configured "
        "chain has no provider with a matching local GMB_*_API_KEY, or set "
        "GMB_REPLY_AI_PROVIDER to template/none."
    )
