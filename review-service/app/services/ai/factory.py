"""Selects AI implementations.

Three ways a generator can resolve, checked in this order:

  1. `REVIEW_AI_PROVIDER` / `REVIEW_QUESTIONNAIRE_AI_PROVIDER` == `template`
     -> the deterministic structural stub (dev / CI / offline).
  2. Otherwise, if `review.ai_provider_configs` has >= 1 enabled row whose
     provider has its `REVIEW_*_API_KEY` set -> the real-provider
     `ProviderRouter` (AI-1). The DB config is authoritative.
  3. Otherwise -> the existing "AI not available" behaviour (review: a
     generator whose `.generate()` raises `NotImplementedError`, mapped to
     a clean 502 with nothing persisted; questionnaire: `NotImplementedError`).

Provider-specific code (SDK imports, model names, keys, request/response
shapes) lives ONLY under `providers/`. Nothing outside `app/services/ai/`
imports a provider, an adapter, the router, or a model name.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.repositories.ai_provider_config_repository import AIProviderConfigRepository
from app.services.ai.input import ReviewGenerationInput, ReviewGenerationResult
from app.services.ai.port import ReviewGenerator
from app.services.ai.provider_factory import build_router, has_usable_provider
from app.services.ai.questionnaire_port import QuestionnaireGenerator
from app.services.ai.router_generators import (
    RouterQuestionnaireGenerator,
    RouterReviewGenerator,
)


class _UnconfiguredReviewGenerator:
    """A `ReviewGenerator` that always fails to generate. Returned when no
    usable provider is configured — so the DI wiring never 500s; the
    service maps the `NotImplementedError` to a clean 502 and persists no
    attempt row."""

    def __init__(self, reason: str) -> None:
        self._reason = reason

    async def generate(self, inputs: ReviewGenerationInput) -> ReviewGenerationResult:  # noqa: ARG002
        raise NotImplementedError(self._reason)


async def get_review_generator(db: AsyncSession, settings: Settings) -> ReviewGenerator:
    if settings.ai_provider == "template":
        from app.services.ai.providers.template_review_generator import TemplateReviewGenerator

        return TemplateReviewGenerator()

    enabled = await AIProviderConfigRepository(db).list_enabled()
    if has_usable_provider(settings, enabled):
        router = build_router(
            settings=settings,
            enabled_configs=enabled,
            per_provider_seconds=settings.review_ai_provider_timeout_seconds,
            chain_seconds=settings.review_ai_chain_timeout_seconds,
        )
        return RouterReviewGenerator(
            router=router,
            min_overlap_ratio=settings.review_ai_min_input_overlap_ratio,
            max_output_tokens=settings.review_ai_max_output_tokens,
        )

    if settings.ai_provider == "none":
        return _UnconfiguredReviewGenerator(
            "AI review generation is not configured (REVIEW_AI_PROVIDER=none)."
        )
    return _UnconfiguredReviewGenerator(
        "AI review generation has no usable provider — configure an enabled "
        "ai_provider_configs row with its REVIEW_*_API_KEY, or set "
        "REVIEW_AI_PROVIDER=template / none."
    )


async def get_questionnaire_generator(
    db: AsyncSession, settings: Settings
) -> QuestionnaireGenerator:
    if settings.questionnaire_ai_provider == "template":
        from app.services.ai.providers.template_generator import TemplateQuestionnaireGenerator

        return TemplateQuestionnaireGenerator()

    enabled = await AIProviderConfigRepository(db).list_enabled()
    if has_usable_provider(settings, enabled):
        router = build_router(
            settings=settings,
            enabled_configs=enabled,
            per_provider_seconds=settings.questionnaire_ai_provider_timeout_seconds,
            chain_seconds=settings.questionnaire_ai_chain_timeout_seconds,
        )
        return RouterQuestionnaireGenerator(
            router=router,
            max_questions=settings.questionnaire_ai_max_questions,
            max_output_tokens=settings.questionnaire_ai_max_output_tokens,
        )

    if settings.questionnaire_ai_provider == "none":
        raise NotImplementedError(
            "Questionnaire AI generation is disabled (REVIEW_QUESTIONNAIRE_AI_PROVIDER=none)."
        )
    raise NotImplementedError(
        "Questionnaire AI generation has no usable provider — configure an enabled "
        "ai_provider_configs row with its REVIEW_*_API_KEY, or set "
        "REVIEW_QUESTIONNAIRE_AI_PROVIDER=template / none."
    )
