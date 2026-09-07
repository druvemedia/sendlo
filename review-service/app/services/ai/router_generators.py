"""AI-1: `ReviewGenerator` / `QuestionnaireGenerator` implementations that
plug the real-provider `ProviderRouter` into the existing domain
abstractions. The domain services see only these — never a router, adapter,
or SDK type.

Both wire the domain's authoritative validator into the router as a
callback, so the locked "exactly one fallback on malformed / output
validation failure" happens inside the single fallback loop, without
duplicating the validation logic (there is one implementation, invoked
once by the router as a gate; the review service does not re-run it, and
the questionnaire service re-invokes the same function only to obtain its
normalised transform for a result the router already accepted).
"""

from __future__ import annotations

from functools import partial

from app.services.ai.errors import AIOutputRejected
from app.services.ai.input import ReviewGenerationInput, ReviewGenerationResult
from app.services.ai.prompts import (
    build_questionnaire_messages,
    build_review_messages,
    questionnaire_json_schema,
)
from app.services.ai.providers.base import AdapterResult
from app.services.ai.questionnaire_input import (
    GeneratedOption,
    GeneratedQuestion,
    QuestionnaireGenerationInput,
    QuestionnaireGenerationResult,
)
from app.services.ai.review_validation import validate_review_output
from app.services.ai.router import ProviderRouter
from app.services.catalog_content import validate_and_normalize_questions
from sendlo_shared.exceptions import ValidationException


class RouterReviewGenerator:
    """Implements the `ReviewGenerator` protocol via the fallback router."""

    def __init__(self, *, router: ProviderRouter, min_overlap_ratio: float, max_output_tokens: int) -> None:
        self._router = router
        self._min_overlap = min_overlap_ratio
        self._max_output_tokens = max_output_tokens

    async def generate(self, inputs: ReviewGenerationInput) -> ReviewGenerationResult:
        system, user = build_review_messages(inputs)
        check = partial(validate_review_output, min_overlap_ratio=self._min_overlap)

        def _validate(res: AdapterResult) -> None:
            ok, reason = check(res.text.strip(), inputs)
            if not ok:
                raise AIOutputRejected(reason=reason or "review_validation_failed")

        rr = await self._router.run(
            system=system,
            user=user,
            max_output_tokens=self._max_output_tokens,
            json_schema=None,
            validate=_validate,
            log_context={"capability": "review"},
        )
        return ReviewGenerationResult(
            text=rr.result.text.strip(),
            provider=rr.provider,
            model=rr.result.model or rr.model,
            prompt_tokens=rr.result.prompt_tokens,
            completion_tokens=rr.result.completion_tokens,
        )


class RouterQuestionnaireGenerator:
    """Implements the `QuestionnaireGenerator` protocol via the fallback router."""

    def __init__(self, *, router: ProviderRouter, max_questions: int, max_output_tokens: int) -> None:
        self._router = router
        self._max_questions = max_questions
        self._max_output_tokens = max_output_tokens

    async def generate(
        self, inputs: QuestionnaireGenerationInput
    ) -> QuestionnaireGenerationResult:
        system, user = build_questionnaire_messages(inputs)

        def _validate(res: AdapterResult) -> None:
            raw = _questions_from_parsed(res.parsed)
            if raw is None:
                raise AIOutputRejected(malformed=True, reason="missing questions array")
            try:
                validate_and_normalize_questions(raw, max_questions=self._max_questions)
            except ValidationException as exc:
                raise AIOutputRejected(reason=str(exc)[:120]) from None

        rr = await self._router.run(
            system=system,
            user=user,
            max_output_tokens=self._max_output_tokens,
            json_schema=questionnaire_json_schema(),
            validate=_validate,
            log_context={"capability": "questionnaire"},
        )

        raw = _questions_from_parsed(rr.result.parsed) or []
        questions = [
            GeneratedQuestion(
                kind=str(q.get("kind", "")),
                prompt=str(q.get("prompt", "")),
                required=bool(q.get("required", False)),
                max_length=q.get("max_length") if isinstance(q.get("max_length"), int) else None,
                options=[
                    GeneratedOption(value=str(o.get("value", "")), label=str(o.get("label", "")))
                    for o in (q.get("options") or [])
                    if isinstance(o, dict)
                ],
            )
            for q in raw
            if isinstance(q, dict)
        ]
        return QuestionnaireGenerationResult(
            questions=questions,
            provider=rr.provider,
            model=rr.result.model or rr.model,
            prompt_tokens=rr.result.prompt_tokens,
            completion_tokens=rr.result.completion_tokens,
        )


def _questions_from_parsed(parsed: dict | None) -> list | None:
    if not isinstance(parsed, dict):
        return None
    q = parsed.get("questions")
    return q if isinstance(q, list) else None


def questionnaire_raw_from_result(result: QuestionnaireGenerationResult) -> list[dict]:
    """The `QuestionnaireDraftService` calls `validate_and_normalize_questions`
    for real (to get the normalised list it persists) on the result the
    router already accepted — this reshapes `QuestionnaireGenerationResult`
    back into the raw dict list that function expects."""
    return [
        {
            "kind": q.kind,
            "prompt": q.prompt,
            "required": q.required,
            "max_length": q.max_length,
            "options": [
                {"value": o.value, "label": o.label, "position": i}
                for i, o in enumerate(q.options)
            ],
        }
        for q in result.questions
    ]
