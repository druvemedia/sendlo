"""AI-COMMON-4: `RouterGMBPostGenerator` — implements `GMBPostGenerator`
by plugging the common `sendlo_ai.ProviderRouter` into GMB's own post
prompt/validation. Mirrors `router_generator.py` (AI-COMMON-3), with
structured (`json_schema`) output instead of plain text — mirrors
review-service's questionnaire generator's use of the router's
`json_schema`/`.parsed` path.
"""

from __future__ import annotations

from app.services.ai.post_input import GMBPostGenerationInput, GMBPostGenerationResult
from app.services.ai.post_prompts import build_post_messages, post_json_schema
from app.services.ai.post_validation import validate_post_output
from sendlo_ai import AdapterResult, AIOutputRejected, ProviderRouter


class RouterGMBPostGenerator:
    """Implements the `GMBPostGenerator` protocol via the fallback router
    owned by `sendlo_ai`."""

    def __init__(self, *, router: ProviderRouter, max_output_tokens: int) -> None:
        self._router = router
        self._max_output_tokens = max_output_tokens

    async def generate(self, inputs: GMBPostGenerationInput) -> GMBPostGenerationResult:
        system, user = build_post_messages(inputs)

        def _validate(res: AdapterResult) -> None:
            # GMB-11A: the adapters normalise a token-limit stop to
            # "length". Such a response is cut off even when its JSON still
            # parses, so it is never a final post — same MALFORMED_OUTPUT
            # one-fallback path as unparseable output.
            if res.finish_reason == "length":
                raise AIOutputRejected(malformed=True, reason="truncated_output")
            ok, reason = validate_post_output(res.parsed, inputs)
            if not ok:
                malformed = reason in ("malformed_structured_output",)
                raise AIOutputRejected(malformed=malformed, reason=reason or "post_validation_failed")

        rr = await self._router.run(
            system=system,
            user=user,
            max_output_tokens=self._max_output_tokens,
            json_schema=post_json_schema(),
            validate=_validate,
            log_context={"capability": "gmb_post"},
        )

        parsed = rr.result.parsed or {}
        body = str(parsed.get("body", "")).strip()
        title = parsed.get("title")
        cta_text = parsed.get("cta_text")
        return GMBPostGenerationResult(
            title=str(title).strip() if isinstance(title, str) and title.strip() else None,
            body=body,
            cta_text=str(cta_text).strip() if isinstance(cta_text, str) and cta_text.strip() else None,
            provider=rr.provider,
            model=rr.result.model or rr.model,
            prompt_tokens=rr.result.prompt_tokens,
            completion_tokens=rr.result.completion_tokens,
        )
