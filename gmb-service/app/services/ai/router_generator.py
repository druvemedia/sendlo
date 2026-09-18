"""AI-COMMON-3: `RouterGMBReplyGenerator` — implements
`GMBReviewReplyGenerator` by plugging the common `sendlo_ai.ProviderRouter`
into GMB's own prompt/validation. Mirrors review-service's
`RouterReviewGenerator` (see `router_generators.py` there).

Wires the domain's authoritative validator into the router as a callback,
so the locked "exactly one fallback on malformed / output validation
failure" rule (owned by `sendlo_ai`) applies here exactly as it does for
review-service — there is one validation implementation
(`reply_validation.validate_reply_output`), invoked once by the router as
a gate.
"""

from __future__ import annotations

from app.services.ai.input import GMBReplyGenerationInput, GMBReplyGenerationResult
from app.services.ai.prompts import build_reply_messages
from app.services.ai.reply_validation import validate_reply_output
from sendlo_ai import AdapterResult, AIOutputRejected, ProviderRouter


class RouterGMBReplyGenerator:
    """Implements the `GMBReviewReplyGenerator` protocol via the fallback
    router owned by `sendlo_ai`."""

    def __init__(self, *, router: ProviderRouter, max_output_tokens: int) -> None:
        self._router = router
        self._max_output_tokens = max_output_tokens

    async def generate(self, inputs: GMBReplyGenerationInput) -> GMBReplyGenerationResult:
        system, user = build_reply_messages(inputs)

        def _validate(res: AdapterResult) -> None:
            ok, reason = validate_reply_output(res.text.strip(), inputs)
            if not ok:
                raise AIOutputRejected(reason=reason or "reply_validation_failed")

        rr = await self._router.run(
            system=system,
            user=user,
            max_output_tokens=self._max_output_tokens,
            json_schema=None,
            validate=_validate,
            log_context={"capability": "gmb_reply"},
        )
        return GMBReplyGenerationResult(
            text=rr.result.text.strip(),
            provider=rr.provider,
            model=rr.result.model or rr.model,
            prompt_tokens=rr.result.prompt_tokens,
            completion_tokens=rr.result.completion_tokens,
        )
