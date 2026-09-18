"""AI-COMMON-3: selects the GMB review-reply generator implementation.

Two ways to resolve, checked in this order — mirrors review-service's own
`app/services/ai/factory.py`:

  1. `GMB_REPLY_AI_PROVIDER == "template"` -> the deterministic structural
     stub (dev/CI/offline default).
  2. Otherwise, if `GMB_REPLY_AI_PROVIDER` names a real provider AND its
     matching `GMB_*_API_KEY` is set -> the real-provider
     `sendlo_ai.ProviderRouter` (via `provider_config.py`'s seam).
  3. Otherwise -> the existing "AI not available" behaviour: a generator
     whose `.generate()` raises `NotImplementedError`, mapped by the
     service to a clean 502 with nothing persisted.

Provider-specific code lives ONLY in `sendlo_ai`. Nothing outside
`app/services/ai/` imports a provider, an adapter, the router, or a model
name.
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


def get_reply_generator(settings: Settings) -> GMBReviewReplyGenerator:
    if settings.gmb_reply_ai_provider == "template":
        from app.services.ai.providers.template_reply_generator import TemplateGMBReplyGenerator

        return TemplateGMBReplyGenerator()

    if has_usable_provider(settings):
        router = build_router(
            settings,
            per_provider_seconds=settings.gmb_reply_ai_provider_timeout_seconds,
            chain_seconds=settings.gmb_reply_ai_chain_timeout_seconds,
        )
        return RouterGMBReplyGenerator(
            router=router, max_output_tokens=settings.gmb_reply_ai_max_output_tokens
        )

    if settings.gmb_reply_ai_provider == "none":
        return _UnconfiguredGMBReplyGenerator(
            "AI reply generation is not configured (GMB_REPLY_AI_PROVIDER=none)."
        )
    return _UnconfiguredGMBReplyGenerator(
        "AI reply generation has no usable provider — set GMB_REPLY_AI_PROVIDER to "
        "openai/gemini/xai with its matching GMB_*_API_KEY, or template/none."
    )
