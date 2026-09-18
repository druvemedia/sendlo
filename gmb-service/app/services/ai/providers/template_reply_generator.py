"""The deterministic structural GMB reply generator (AI-COMMON-3).

This is a **stub provider, NOT a language model** — mirrors review-service's
`TemplateReviewGenerator`. It composes a reply purely by stitching together
text already present in `GMBReplyGenerationInput` (business name, sign-off,
a fixed rating-keyed opener) — it invents nothing, so it ships and is
testable (dev/CI/offline default) without any provider SDK, credentials,
or security approval. `provider` is reported as `"template"` — never
conflated with genuine AI.
"""

from __future__ import annotations

from app.services.ai.input import GMBReplyGenerationInput, GMBReplyGenerationResult

_PROVIDER = "template"
_MODEL = "structural-v1"

_POSITIVE_OPENERS = "Thank you so much for the kind words"
_NEGATIVE_OPENERS = "Thank you for sharing this, and we're sorry to hear about your experience"
_NEUTRAL_OPENERS = "Thank you for taking the time to leave a review"


def _opener(star_rating: int | None) -> str:
    if star_rating is not None and star_rating >= 4:
        return _POSITIVE_OPENERS
    if star_rating is not None and star_rating <= 2:
        return _NEGATIVE_OPENERS
    return _NEUTRAL_OPENERS


class TemplateGMBReplyGenerator:
    """Deterministic `GMBReviewReplyGenerator` — structural, no LLM."""

    async def generate(self, inputs: GMBReplyGenerationInput) -> GMBReplyGenerationResult:
        parts: list[str] = [f"{_opener(inputs.star_rating)}, {inputs.business_name}."]

        if inputs.star_rating is not None and inputs.star_rating <= 2:
            if inputs.escalation_contact:
                parts.append(f"Please reach out to us at {inputs.escalation_contact} so we can make this right.")
            else:
                parts.append("We'd welcome the chance to make this right — please reach out to us directly.")
        elif inputs.star_rating is not None and inputs.star_rating >= 4:
            parts.append("We look forward to welcoming you back soon.")

        if inputs.sign_off:
            parts.append(inputs.sign_off)

        text = " ".join(p for p in parts if p).strip()
        if len(text) > inputs.max_chars:
            text = text[: inputs.max_chars].rstrip()

        return GMBReplyGenerationResult(
            text=text,
            provider=_PROVIDER,
            model=_MODEL,
            prompt_tokens=None,
            completion_tokens=None,
        )
