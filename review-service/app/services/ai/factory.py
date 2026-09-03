"""Selects AI implementations from settings.

Two independent boundaries:

  - `get_questionnaire_generator()` (RC-2 AI) — a config-time tool that
    drafts question sets. `template` (the deterministic structural
    generator) ships now; a real LLM provider is still pending.
  - `get_review_generator()` (RC-4) — per-customer review generation.
    Still unimplemented.

Provider-specific code lives ONLY under `providers/`. Nothing outside
`app/services/ai/` imports a provider or a model name.
"""

from app.core.config import get_settings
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


def get_review_generator() -> ReviewGenerator:
    settings = get_settings()
    raise NotImplementedError(
        "AI review generation is not part of RC-1/RC-2/RC-3 "
        f"(REVIEW_AI_PROVIDER={settings.ai_provider!r}). RC-4 wires a provider "
        "under app/services/ai/providers/ behind this factory."
    )
