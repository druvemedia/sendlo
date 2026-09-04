"""Selects AI implementations from settings.

Two independent boundaries:

  - `get_questionnaire_generator()` (RC-2 AI) — a config-time tool that
    drafts question sets. `template` (the deterministic structural
    generator) ships; a real LLM provider is still pending.
  - `get_review_generator()` (RC-4) — per-customer review generation, run
    in the public customer runtime (explicitly allowed for RC-4, unlike
    the RC-2-AI questionnaire generator). `none` (default) and `template`
    ship; a real LLM provider is still pending.

Provider-specific code lives ONLY under `providers/`. Nothing outside
`app/services/ai/` imports a provider or a model name.

`get_review_generator()` never raises at wiring time: an unconfigured or
pending provider returns a generator whose `.generate()` raises
`NotImplementedError`, which the review-generation service turns into a
clean 502 (and persists nothing).
"""

from app.core.config import get_settings
from app.services.ai.input import ReviewGenerationInput, ReviewGenerationResult
from app.services.ai.port import ReviewGenerator
from app.services.ai.questionnaire_port import QuestionnaireGenerator


def get_questionnaire_generator() -> QuestionnaireGenerator:
    provider = get_settings().questionnaire_ai_provider
    if provider == "template":
        from app.services.ai.providers.template_generator import TemplateQuestionnaireGenerator

        return TemplateQuestionnaireGenerator()
    if provider == "none":
        raise NotImplementedError(
            "Questionnaire AI generation is disabled (REVIEW_QUESTIONNAIRE_AI_PROVIDER=none)."
        )
    raise NotImplementedError(
        f"No questionnaire generator is wired for provider {provider!r}. A real LLM "
        "provider (SDK + credentials + approval) is still pending; only 'template' "
        "(deterministic, structural) is implemented."
    )


class _UnconfiguredReviewGenerator:
    """A `ReviewGenerator` that always fails to generate. Returned when
    `REVIEW_AI_PROVIDER` is `none` or names a provider that is not yet
    implemented — so the DI wiring never 500s; the service maps the
    `NotImplementedError` to a clean 502 and persists no attempt row."""

    def __init__(self, reason: str) -> None:
        self._reason = reason

    async def generate(self, inputs: ReviewGenerationInput) -> ReviewGenerationResult:  # noqa: ARG002
        raise NotImplementedError(self._reason)


def get_review_generator() -> ReviewGenerator:
    provider = get_settings().ai_provider
    if provider == "template":
        from app.services.ai.providers.template_review_generator import TemplateReviewGenerator

        return TemplateReviewGenerator()
    if provider == "none":
        return _UnconfiguredReviewGenerator(
            "AI review generation is not configured (REVIEW_AI_PROVIDER=none)."
        )
    return _UnconfiguredReviewGenerator(
        f"No review generator is wired for provider {provider!r}. A real LLM provider "
        "(SDK + credentials + security approval) is still pending; only 'template' "
        "(deterministic, structural — NOT an LLM) is implemented."
    )
