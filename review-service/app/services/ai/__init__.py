"""AI — the anti-corruption boundary.

Two independent capabilities, both provider-abstracted here:

  - **Questionnaire draft generation** (RC-2 AI): `QuestionnaireGenerator`
    + its dataclasses. A config-time tool. The deterministic `template`
    provider ships now; a real LLM provider is pending.
  - **Review generation** (RC-4): `ReviewGenerator` + its dataclasses.
    Per-customer-session, still unimplemented.

The rule (RC-0 audit §3.7): provider-specific code — SDK imports, model
names, request/response shapes, keys — lives ONLY under
`app/services/ai/providers/`. Sessions, questionnaire logic, API handlers,
database models, business context, and analytics depend on the ports and
the plain dataclasses, never on a provider type.
"""

from app.services.ai.input import (
    GroundedAnswer,
    ReviewGenerationInput,
    ReviewGenerationResult,
)
from app.services.ai.port import ReviewGenerator
from app.services.ai.questionnaire_input import (
    GeneratedOption,
    GeneratedQuestion,
    QuestionnaireGenerationInput,
    QuestionnaireGenerationResult,
)
from app.services.ai.questionnaire_port import QuestionnaireGenerator

__all__ = [
    "GeneratedOption",
    "GeneratedQuestion",
    "GroundedAnswer",
    "QuestionnaireGenerationInput",
    "QuestionnaireGenerationResult",
    "QuestionnaireGenerator",
    "ReviewGenerationInput",
    "ReviewGenerationResult",
    "ReviewGenerator",
]
