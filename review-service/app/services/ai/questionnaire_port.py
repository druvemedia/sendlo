"""The `QuestionnaireGenerator` port — the only questionnaire-AI surface
the rest of review-service is allowed to know about (RC-2 AI).

Distinct from `ReviewGenerator` (RC-4): the questionnaire generator is a
**configuration-time** tool that drafts question sets a human then
publishes; the review generator is a per-customer-session operation. They
share a package and a discipline, nothing else.
"""

from typing import Protocol, runtime_checkable

from app.services.ai.questionnaire_input import (
    QuestionnaireGenerationInput,
    QuestionnaireGenerationResult,
)


@runtime_checkable
class QuestionnaireGenerator(Protocol):
    """Turns a `QuestionnaireGenerationInput` into a set of proposed
    questions. Implementations live under `providers/`. Never invoked in
    the public customer flow."""

    async def generate(
        self, inputs: QuestionnaireGenerationInput
    ) -> QuestionnaireGenerationResult: ...
