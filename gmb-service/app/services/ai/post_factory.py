"""AI-COMMON-4: selects the GMB post generator implementation. Mirrors
`factory.py`'s (AI-COMMON-3) three-way dispatch exactly:

  1. `GMB_POST_AI_PROVIDER == "template"` -> the deterministic structural
     stub (dev/CI/offline default).
  2. Otherwise, if `GMB_POST_AI_PROVIDER` names a real provider AND its
     matching `GMB_*_API_KEY` is set -> the real-provider
     `sendlo_ai.ProviderRouter` (via `post_provider_config.py`'s seam).
  3. Otherwise -> the existing "AI not available" behaviour: a generator
     whose `.generate()` raises `NotImplementedError`, mapped by the
     service to a clean 502 with nothing persisted.
"""

from __future__ import annotations

from app.core.config import Settings
from app.services.ai.post_input import GMBPostGenerationInput, GMBPostGenerationResult
from app.services.ai.post_port import GMBPostGenerator
from app.services.ai.post_provider_config import build_router, has_usable_provider
from app.services.ai.post_router_generator import RouterGMBPostGenerator


class _UnconfiguredGMBPostGenerator:
    """A `GMBPostGenerator` that always fails to generate. Returned when
    no usable provider is configured — so the DI wiring never 500s; the
    service maps the `NotImplementedError` to a clean 502 and persists no
    attempt row."""

    def __init__(self, reason: str) -> None:
        self._reason = reason

    async def generate(self, inputs: GMBPostGenerationInput) -> GMBPostGenerationResult:  # noqa: ARG002
        raise NotImplementedError(self._reason)


def get_post_generator(settings: Settings) -> GMBPostGenerator:
    if settings.gmb_post_ai_provider == "template":
        from app.services.ai.providers.template_post_generator import TemplateGMBPostGenerator

        return TemplateGMBPostGenerator()

    if has_usable_provider(settings):
        router = build_router(
            settings,
            per_provider_seconds=settings.gmb_post_ai_provider_timeout_seconds,
            chain_seconds=settings.gmb_post_ai_chain_timeout_seconds,
        )
        return RouterGMBPostGenerator(
            router=router, max_output_tokens=settings.gmb_post_ai_max_output_tokens
        )

    if settings.gmb_post_ai_provider == "none":
        return _UnconfiguredGMBPostGenerator(
            "AI post generation is not configured (GMB_POST_AI_PROVIDER=none)."
        )
    return _UnconfiguredGMBPostGenerator(
        "AI post generation has no usable provider — set GMB_POST_AI_PROVIDER to "
        "openai/gemini/xai with its matching GMB_*_API_KEY, or template/none."
    )
