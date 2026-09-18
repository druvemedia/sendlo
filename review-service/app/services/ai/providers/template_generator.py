"""The deterministic structural questionnaire generator (RC-2 AI).

This is a **stub provider**, not a language model. It composes a small,
valid question set purely by interpolating the *input fields* — so a draft
for "Haircut" differs from one for "Hair Colour" because the service name
and context differ, not because of any `if niche == ...` branch. It exists
so the whole draft/validate/publish lifecycle can ship and be tested now.

RC-9: `inputs.combined` (True only for a niche's combined questionnaire —
see `QuestionnaireDraftService`) selects a SECOND, fixed 3-question
template with locked semantic roles instead of the original one:

    Q1 — main service/product/treatment/experience (MULTI_SELECT,
         reusing the same emphasize-driven highlight-options logic as the
         legacy template's own Q3, since that's already the right shape
         for "what did you like about what you had")
    Q2 — staff/team/service delivery (SINGLE_SELECT rating; deliberately
         carries NO niche interpolation at all — "staff or team" already
         reads correctly for every niche without needing to know what
         kind of business this is)
    Q3 — overall experience (SINGLE_SELECT rating)

Both branches interpolate only `inputs.service_name` (a niche's own name
for the combined branch, data — never a branch on WHICH niche it is), so
this stays a single deterministic code path for every niche. The legacy
branch (`combined=False`, the default — every pre-RC-9 caller) is
byte-for-byte the original 3 questions, unchanged, so existing per-service
drafts/tests are unaffected.

A real LLM provider (SDK + credentials + approval) is still pending; when
one is added it slots in behind `factory.get_questionnaire_generator()`
and this file is untouched. `provider` is reported as `"template"` and
`generated_by` on the resulting version is still `AI` — the two are
recorded separately precisely so "AI-authored" and "which engine" never
get conflated.
"""

from app.models.enums import QuestionKind
from app.services.ai.questionnaire_input import (
    GeneratedOption,
    GeneratedQuestion,
    QuestionnaireGenerationInput,
    QuestionnaireGenerationResult,
)

_PROVIDER = "template"
_MODEL = "structural-v1"

_RATING_OPTIONS = [
    GeneratedOption("excellent", "Excellent"),
    GeneratedOption("good", "Good"),
    GeneratedOption("okay", "Okay"),
    GeneratedOption("poor", "Poor"),
]
_EXPECTATION_OPTIONS = [
    GeneratedOption("exceeded", "Exceeded my expectations"),
    GeneratedOption("met", "Met my expectations"),
    GeneratedOption("fell_short", "Fell short of my expectations"),
]
_GENERIC_HIGHLIGHTS = [
    GeneratedOption("result", "The result"),
    GeneratedOption("staff", "The staff"),
    GeneratedOption("value", "The value for money"),
    GeneratedOption("atmosphere", "The atmosphere"),
    GeneratedOption("communication", "The communication"),
]


def _slug(text: str) -> str:
    keep = [c.lower() if c.isalnum() else "_" for c in text.strip()]
    s = "".join(keep).strip("_")
    while "__" in s:
        s = s.replace("__", "_")
    return s[:120] or "option"


class TemplateQuestionnaireGenerator:
    """Deterministic `QuestionnaireGenerator` — structural, no LLM."""

    async def generate(
        self, inputs: QuestionnaireGenerationInput
    ) -> QuestionnaireGenerationResult:
        service = inputs.service_name.strip() or "service"

        highlight_options: list[GeneratedOption] = []
        seen: set[str] = set()
        for label in inputs.emphasize:
            value = _slug(label)
            if value in seen:
                continue
            seen.add(value)
            highlight_options.append(GeneratedOption(value, label.strip()[:500]))
        if len(highlight_options) < 2:
            for opt in _GENERIC_HIGHLIGHTS:
                if opt.value in seen:
                    continue
                seen.add(opt.value)
                highlight_options.append(opt)
        highlight_options = highlight_options[:8]

        if inputs.combined:
            # RC-9: the combined-questionnaire's locked semantic roles —
            # main offering, staff/team, overall — see module docstring.
            questions: list[GeneratedQuestion] = [
                GeneratedQuestion(
                    kind=QuestionKind.MULTI_SELECT.value,
                    prompt=f"What did you like most about the products, services, or "
                    f"treatments you experienced at {service}?",
                    required=True,
                    options=highlight_options,
                ),
                GeneratedQuestion(
                    kind=QuestionKind.SINGLE_SELECT.value,
                    prompt="How was your experience with our staff or team?",
                    required=True,
                    options=list(_RATING_OPTIONS),
                ),
                GeneratedQuestion(
                    kind=QuestionKind.SINGLE_SELECT.value,
                    prompt=f"How would you describe your overall experience at {service}?",
                    required=True,
                    options=list(_RATING_OPTIONS),
                ),
            ]
        else:
            questions = [
                GeneratedQuestion(
                    kind=QuestionKind.SINGLE_SELECT.value,
                    prompt=f"How would you rate your {service} experience?",
                    required=True,
                    options=list(_RATING_OPTIONS),
                ),
                GeneratedQuestion(
                    kind=QuestionKind.SINGLE_SELECT.value,
                    prompt=f"How did the {service} compare to what you expected?",
                    required=True,
                    options=list(_EXPECTATION_OPTIONS),
                ),
                GeneratedQuestion(
                    kind=QuestionKind.MULTI_SELECT.value,
                    prompt=f"What stood out about your {service}?",
                    required=False,
                    options=highlight_options,
                ),
            ]

        max_q = max(1, inputs.max_questions)
        return QuestionnaireGenerationResult(
            questions=questions[:max_q],
            provider=_PROVIDER,
            model=_MODEL,
            prompt_tokens=None,
            completion_tokens=None,
        )
