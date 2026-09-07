"""AI-1: `RouterReviewGenerator` / `RouterQuestionnaireGenerator` — the
domain-abstraction implementations that plug `ProviderRouter` into the
existing `ReviewGenerator` / `QuestionnaireGenerator` protocols.

Fake `ProviderAdapter`s only (no SDK, no network). Asserts the Sendlo
validator is authoritative and drives the locked one-fallback rule, that
the winning provider/model/token usage propagate, and that a safety
refusal is terminal.
"""

from __future__ import annotations

import pytest

from app.services.ai.errors import AIErrorKind, ProviderError
from app.services.ai.input import GroundedAnswer, ReviewGenerationInput
from app.services.ai.providers.base import AdapterResult
from app.services.ai.questionnaire_input import QuestionnaireGenerationInput
from app.services.ai.router import ProviderPlan, ProviderRouter
from app.services.ai.router_generators import (
    RouterQuestionnaireGenerator,
    RouterReviewGenerator,
)

pytestmark = pytest.mark.asyncio

_GROUNDED = "The haircut and colour were great and the whole salon felt calm and unhurried."
_UNGROUNDED = (
    "Absolutely phenomenal transcendent luxury beyond every conceivable expectation imaginable."
)


class _FakeAdapter:
    def __init__(self, name, *, text="", parsed=None, finish="stop", exc=None,
                 prompt_tokens=7, completion_tokens=11):
        self.name = name
        self._text, self._parsed, self._finish, self._exc = text, parsed, finish, exc
        self._pt, self._ct = prompt_tokens, completion_tokens
        self.calls = 0

    async def complete(self, *, model, system, user, max_output_tokens, timeout_seconds,
                       json_schema=None):
        self.calls += 1
        if self._exc is not None:
            raise self._exc
        return AdapterResult(
            text=self._text, parsed=self._parsed, model=model,
            prompt_tokens=self._pt, completion_tokens=self._ct,
            finish_reason=self._finish, request_id="r1",
        )


def _router(*plans):
    return ProviderRouter(
        plans=[ProviderPlan(adapter=a, model=m) for a, m in plans],
        per_provider_seconds=15.0, chain_seconds=45.0,
    )


def _review_input() -> ReviewGenerationInput:
    return ReviewGenerationInput(
        rating=5,
        business_name="Skyra Salon",
        services=["Haircut", "Colour"],
        qa=[GroundedAnswer(question_prompt="What stood out?", answer_text="calm unhurried salon",
                           kind="TEXT")],
        customer_words=_GROUNDED,
        max_chars=1200,
    )


def _q_input() -> QuestionnaireGenerationInput:
    return QuestionnaireGenerationInput(
        service_name="Haircut", service_slug="haircut", business_name="Skyra Salon",
        max_questions=6,
    )


_VALID_Q = {"questions": [
    {"kind": "TEXT", "prompt": "What did you like most about the visit?", "required": True},
    {"kind": "SINGLE_SELECT", "prompt": "Would you book again?",
     "options": [{"value": "yes", "label": "Yes"}, {"value": "no", "label": "No"}]},
]}
_BAD_KIND_Q = {"questions": [{"kind": "RATING", "prompt": "Rate 1-5"}]}


# ======================================================================
# Review
# ======================================================================
async def test_review_success_propagates_provider_model_tokens():
    a = _FakeAdapter("OPENAI", text=_GROUNDED, prompt_tokens=31, completion_tokens=42)
    gen = RouterReviewGenerator(router=_router((a, "gpt-5-mini")), min_overlap_ratio=0.35,
                                max_output_tokens=600)
    out = await gen.generate(_review_input())
    assert out.provider == "OPENAI"
    assert out.model == "gpt-5-mini"
    assert (out.prompt_tokens, out.completion_tokens) == (31, 42)
    assert out.text == _GROUNDED


async def test_review_ungrounded_output_falls_back_exactly_once_then_succeeds():
    a = _FakeAdapter("OPENAI", text=_UNGROUNDED)
    b = _FakeAdapter("GEMINI", text=_GROUNDED)
    gen = RouterReviewGenerator(router=_router((a, "x"), (b, "y")), min_overlap_ratio=0.35,
                                max_output_tokens=600)
    out = await gen.generate(_review_input())
    assert out.provider == "GEMINI"
    assert a.calls == 1 and b.calls == 1


async def test_review_ungrounded_everywhere_raises_validation_error():
    a = _FakeAdapter("OPENAI", text=_UNGROUNDED)
    b = _FakeAdapter("GEMINI", text=_UNGROUNDED)
    c = _FakeAdapter("XAI", text=_GROUNDED)
    gen = RouterReviewGenerator(router=_router((a, "x"), (b, "y"), (c, "z")),
                                min_overlap_ratio=0.35, max_output_tokens=600)
    with pytest.raises(ProviderError) as exc:
        await gen.generate(_review_input())
    assert exc.value.kind is AIErrorKind.VALIDATION_ERROR
    assert c.calls == 0  # only ONE output-fallback is allowed


async def test_review_safety_refusal_is_terminal_no_fallback():
    a = _FakeAdapter("OPENAI", exc=ProviderError(AIErrorKind.SAFETY_REFUSAL, provider="OPENAI"))
    b = _FakeAdapter("GEMINI", text=_GROUNDED)
    gen = RouterReviewGenerator(router=_router((a, "x"), (b, "y")), min_overlap_ratio=0.35,
                                max_output_tokens=600)
    with pytest.raises(ProviderError) as exc:
        await gen.generate(_review_input())
    assert exc.value.kind is AIErrorKind.SAFETY_REFUSAL
    assert b.calls == 0


# ======================================================================
# Questionnaire
# ======================================================================
async def test_questionnaire_success_parses_structured_output():
    a = _FakeAdapter("OPENAI", text="{}", parsed=_VALID_Q)
    gen = RouterQuestionnaireGenerator(router=_router((a, "gpt-5")), max_questions=6,
                                      max_output_tokens=3000)
    out = await gen.generate(_q_input())
    assert out.provider == "OPENAI"
    assert [q.kind for q in out.questions] == ["TEXT", "SINGLE_SELECT"]
    assert out.questions[1].options[0].value == "yes"


async def test_questionnaire_missing_questions_array_falls_back_once():
    a = _FakeAdapter("OPENAI", text="{}", parsed={"not_questions": []})
    b = _FakeAdapter("GEMINI", text="{}", parsed=_VALID_Q)
    gen = RouterQuestionnaireGenerator(router=_router((a, "x"), (b, "y")), max_questions=6,
                                      max_output_tokens=3000)
    out = await gen.generate(_q_input())
    assert out.provider == "GEMINI"
    assert a.calls == 1 and b.calls == 1


async def test_questionnaire_sendlo_validation_is_authoritative():
    # Provider returns a well-formed JSON object whose questions violate a
    # Sendlo catalog rule (unknown kind) -> AIOutputRejected -> one fallback.
    a = _FakeAdapter("OPENAI", text="{}", parsed=_BAD_KIND_Q)
    b = _FakeAdapter("GEMINI", text="{}", parsed=_BAD_KIND_Q)
    gen = RouterQuestionnaireGenerator(router=_router((a, "x"), (b, "y")), max_questions=6,
                                      max_output_tokens=3000)
    with pytest.raises(ProviderError) as exc:
        await gen.generate(_q_input())
    assert exc.value.kind is AIErrorKind.VALIDATION_ERROR


async def test_questionnaire_over_max_questions_is_rejected():
    over = {"questions": [
        {"kind": "TEXT", "prompt": f"Question number {i}?", "required": False} for i in range(9)
    ]}
    a = _FakeAdapter("OPENAI", text="{}", parsed=over)
    b = _FakeAdapter("GEMINI", text="{}", parsed=over)
    gen = RouterQuestionnaireGenerator(router=_router((a, "x"), (b, "y")), max_questions=6,
                                      max_output_tokens=3000)
    with pytest.raises(ProviderError):
        await gen.generate(_q_input())
