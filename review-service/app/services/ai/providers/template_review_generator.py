"""The deterministic structural review generator (RC-4).

This is a **stub provider, NOT a language model**. It composes a review by
stitching together text that is already in the `ReviewGenerationInput` —
the customer's own words, the option labels from their answers, the
service names — plus a short fixed opener keyed off the rating. It invents
nothing. It exists so the whole generate / validate / persist / regenerate
/ edit lifecycle ships and is testable now, exactly as
`TemplateQuestionnaireGenerator` did for RC-2 AI.

A real LLM provider (SDK + credentials + security approval) is still
pending; when one is added it slots in behind
`factory.get_review_generator()` and this file is untouched. `provider` is
reported as `"template"` — never conflated with genuine AI.

It carries no factuality or grounding guarantee beyond "every content word
comes from the input"; for a real LLM, grounding is the prompt's job and
the service's output validation is only a plausibility backstop.
"""

from app.services.ai.input import ReviewGenerationInput, ReviewGenerationResult

_PROVIDER = "template"
_MODEL = "structural-v1"

_OPENERS = {
    5: "Really happy with my visit",
    4: "A good experience overall",
}
_DEFAULT_OPENER = "A positive experience"


def _join(items: list[str]) -> str:
    items = [i for i in items if i]
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + " and " + items[-1]


class TemplateReviewGenerator:
    """Deterministic `ReviewGenerator` — structural, no LLM."""

    async def generate(self, inputs: ReviewGenerationInput) -> ReviewGenerationResult:
        opener = _OPENERS.get(inputs.rating, _DEFAULT_OPENER)
        services = _join([s.strip() for s in inputs.services if s.strip()])
        if services:
            opener = f"{opener} for the {services}"
        parts: list[str] = [opener.rstrip(".") + "."]

        words = (inputs.customer_words or "").strip()
        if words:
            parts.append(words)

        highlights = [
            a.answer_text.strip()
            for a in inputs.qa
            if a.kind != "TEXT" and a.answer_text.strip()
        ]
        if highlights:
            parts.append(f"What stood out: {_join(highlights[:4])}.")

        text = " ".join(p for p in parts if p).strip()
        if len(text) > inputs.max_chars:
            text = text[: inputs.max_chars].rstrip()

        return ReviewGenerationResult(
            text=text or (opener.rstrip(".") + "."),
            provider=_PROVIDER,
            model=_MODEL,
            prompt_tokens=None,
            completion_tokens=None,
        )
