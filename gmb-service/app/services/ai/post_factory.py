"""AI-COMMON-4/5: selects the GMB post generator implementation. Mirrors
`factory.py`'s (AI-COMMON-3/5) three-way dispatch exactly:

  1. `GMB_POST_AI_PROVIDER == "template"` -> the deterministic structural
     stub (explicit dev/CI/offline escape hatch, never production truth).
  2. `GMB_POST_AI_PROVIDER == "none"` -> explicitly disabled.
  3. Otherwise (production default) -> "remote": resolve the chain from
     Review Service via `post_provider_config.py` (AI-COMMON-5), paired
     with GMB's own local `GMB_*_API_KEY`.

A config-retrieval failure propagates straight out of this factory — see
`factory.py`'s docstring for why that must never be caught here.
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


async def get_post_generator(settings: Settings) -> GMBPostGenerator:
    if settings.gmb_post_ai_provider == "template":
        from app.services.ai.providers.template_post_generator import TemplateGMBPostGenerator

        return TemplateGMBPostGenerator()

    if settings.gmb_post_ai_provider == "none":
        return _UnconfiguredGMBPostGenerator(
            "AI post generation is not configured (GMB_POST_AI_PROVIDER=none)."
        )

    if await has_usable_provider(settings):
        router = await build_router(
            settings,
            per_provider_seconds=settings.gmb_post_ai_provider_timeout_seconds,
            chain_seconds=settings.gmb_post_ai_chain_timeout_seconds,
        )
        return RouterGMBPostGenerator(
            router=router, max_output_tokens=settings.gmb_post_ai_max_output_tokens
        )

    return _UnconfiguredGMBPostGenerator(
        "AI post generation has no usable provider — Review Service's configured "
        "chain has no provider with a matching local GMB_*_API_KEY, or set "
        "GMB_POST_AI_PROVIDER to template/none."
    )
