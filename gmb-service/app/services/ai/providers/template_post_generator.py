"""The deterministic structural GMB post generator (AI-COMMON-4).

This is a **stub provider, NOT a language model** — mirrors
`template_reply_generator.py`. It composes a post purely by stitching
together text already present in `GMBPostGenerationInput` — it invents
nothing, so it ships and is testable (dev/CI/offline default) without any
provider SDK, credentials, or security approval. `provider` is reported
as `"template"` — never conflated with genuine AI.
"""

from __future__ import annotations

from app.models.enums import GmbPostType
from app.services.ai.post_input import GMBPostGenerationInput, GMBPostGenerationResult

_PROVIDER = "template"
_MODEL = "structural-v1"


class TemplateGMBPostGenerator:
    """Deterministic `GMBPostGenerator` — structural, no LLM."""

    async def generate(self, inputs: GMBPostGenerationInput) -> GMBPostGenerationResult:
        post_type = GmbPostType(inputs.post_type)
        parts: list[str] = []

        if post_type is GmbPostType.OFFER and inputs.offer_details:
            parts.append(f"{inputs.business_name}: {inputs.offer_details}")
        elif post_type is GmbPostType.EVENT and inputs.event_details:
            parts.append(f"{inputs.business_name}: {inputs.event_details}")
        elif inputs.topic:
            parts.append(f"{inputs.business_name}: {inputs.topic}")
        else:
            parts.append(f"An update from {inputs.business_name}.")

        if inputs.details:
            parts.append(inputs.details)
        if inputs.sign_off:
            parts.append(inputs.sign_off)

        body = " ".join(p for p in parts if p).strip()
        if len(body) > inputs.max_chars:
            body = body[: inputs.max_chars].rstrip()

        return GMBPostGenerationResult(
            title=inputs.topic,
            body=body,
            cta_text=inputs.cta_text,
            provider=_PROVIDER,
            model=_MODEL,
            prompt_tokens=None,
            completion_tokens=None,
            # GMB-12G-1: no relevance reasoning happens here, so never a rejection.
            topic_fit="related",
        )
