"""AI-COMMON-4: `RouterGMBPostGenerator` — implements `GMBPostGenerator`
by plugging the common `sendlo_ai.ProviderRouter` into GMB's own post
prompt/validation. Mirrors `router_generator.py` (AI-COMMON-3), with
structured (`json_schema`) output instead of plain text — mirrors
review-service's questionnaire generator's use of the router's
`json_schema`/`.parsed` path.
"""

from __future__ import annotations

from app.services.ai.post_input import GMBPostGenerationInput, GMBPostGenerationResult
from app.services.ai.post_prompts import TOPIC_FIT_RELATED, TOPIC_FIT_VALUES, build_post_messages, post_json_schema
from app.services.ai.post_validation import UNRELATED_TOPIC, unsupported_service_diagnostics, validate_post_output
from sendlo_ai import AdapterResult, AIErrorKind, AIOutputRejected, ProviderError, ProviderRouter

_OUTPUT_REJECTION_KINDS = (AIErrorKind.VALIDATION_ERROR, AIErrorKind.MALFORMED_OUTPUT)


class PostOutputRejectedError(ProviderError):
    """GMB-11E: the router's final output-rejection error, re-raised with the
    validator's machine-readable `rejection_reason` and the rejected output's
    normalised `finish_reason` (None when the provider supplied none). Still a
    `ProviderError` of the same kind/provider/model, so every existing handler
    is unaffected. GMB-13A (F-2): `rejection_tokens` carries the sanitised
    ungrounded words behind an `unsupported_service` rejection (empty otherwise)
    — for logs only, never an API response."""

    def __init__(
        self,
        source: ProviderError,
        *,
        rejection_reason: str,
        finish_reason: str | None,
        rejection_tokens: tuple[str, ...] = (),
    ) -> None:
        super().__init__(source.kind, provider=source.provider, model=source.model, detail=source.detail)
        self.rejection_reason = rejection_reason
        self.finish_reason = finish_reason
        self.rejection_tokens = rejection_tokens


class RouterGMBPostGenerator:
    """Implements the `GMBPostGenerator` protocol via the fallback router
    owned by `sendlo_ai`."""

    def __init__(self, *, router: ProviderRouter, max_output_tokens: int) -> None:
        self._router = router
        self._max_output_tokens = max_output_tokens

    async def generate(self, inputs: GMBPostGenerationInput) -> GMBPostGenerationResult:
        system, user = build_post_messages(inputs)
        # GMB-11E: (reason, finish_reason, tokens) of each rejected output, in order —
        # the last one is the output behind the router's final rejection error.
        rejected: list[tuple[str, str | None, tuple[str, ...]]] = []

        def _validate(res: AdapterResult) -> None:
            # GMB-11A: the adapters normalise a token-limit stop to
            # "length". Such a response is cut off even when its JSON still
            # parses, so it is never a final post — same MALFORMED_OUTPUT
            # one-fallback path as unparseable output.
            if res.finish_reason == "length":
                rejected.append(("truncated_output", res.finish_reason, ()))
                raise AIOutputRejected(malformed=True, reason="truncated_output")
            ok, reason = validate_post_output(res.parsed, inputs)
            if not ok:
                reason = reason or "post_validation_failed"
                tokens = unsupported_service_diagnostics(res.parsed, inputs) if reason == "unsupported_service" else ()
                rejected.append((reason, res.finish_reason, tokens))
                malformed = reason in ("malformed_structured_output",)
                # GMB-12G-1: an unrelated topic is a property of the owner's INPUT —
                # another provider would get the same topic, so never spend the fallback.
                raise AIOutputRejected(malformed=malformed, reason=reason, terminal=reason == UNRELATED_TOPIC)

        try:
            rr = await self._router.run(
                system=system,
                user=user,
                max_output_tokens=self._max_output_tokens,
                json_schema=post_json_schema(),
                validate=_validate,
                log_context={"capability": "gmb_post"},
            )
        except ProviderError as exc:
            if exc.kind in _OUTPUT_REJECTION_KINDS and rejected:
                reason, finish_reason, tokens = rejected[-1]
                raise PostOutputRejectedError(
                    exc, rejection_reason=reason, finish_reason=finish_reason, rejection_tokens=tokens
                ) from exc
            raise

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
            topic_fit=parsed.get("topic_fit") if parsed.get("topic_fit") in TOPIC_FIT_VALUES else TOPIC_FIT_RELATED,
        )
