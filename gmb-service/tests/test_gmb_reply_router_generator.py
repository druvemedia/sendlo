"""`RouterGMBReplyGenerator` — the domain-abstraction implementation that
plugs `sendlo_ai.ProviderRouter` into GMB's own `GMBReviewReplyGenerator`
protocol. Fake `ProviderAdapter`s only (no SDK, no network). Asserts the
GMB validator is authoritative and drives the locked one-fallback rule,
that the winning provider/model/token usage propagate, and that a safety
refusal is terminal — mirrors review-service's
`test_ai_router_generators.py`.
"""

from __future__ import annotations

import pytest

from app.services.ai.input import GMBReplyGenerationInput
from app.services.ai.router_generator import RouterGMBReplyGenerator
from sendlo_ai import AdapterResult, AIErrorKind, ProviderError, ProviderPlan, ProviderRouter

pytestmark = pytest.mark.asyncio

_GROUNDED_REPLY = "Thank you so much for the kind words! We're thrilled you loved your haircut."
_LEAKY_REPLY = "As an AI language model, thanks for the review!"


class _FakeAdapter:
    def __init__(self, name, *, text="", finish="stop", exc=None,
                 prompt_tokens=7, completion_tokens=11):
        self.name = name
        self._text, self._finish, self._exc = text, finish, exc
        self._pt, self._ct = prompt_tokens, completion_tokens
        self.calls = 0

    async def complete(self, *, model, system, user, max_output_tokens, timeout_seconds,
                       json_schema=None):
        self.calls += 1
        if self._exc is not None:
            raise self._exc
        return AdapterResult(
            text=self._text, parsed=None, model=model,
            prompt_tokens=self._pt, completion_tokens=self._ct,
            finish_reason=self._finish, request_id="r1",
        )


def _router(*plans):
    return ProviderRouter(
        plans=[ProviderPlan(adapter=a, model=m) for a, m in plans],
        per_provider_seconds=15.0, chain_seconds=45.0,
    )


def _reply_input(**overrides) -> GMBReplyGenerationInput:
    defaults = dict(
        review_text="Loved the haircut, very friendly staff!",
        star_rating=5,
        reviewer_display_name="Jane D.",
        business_name="Skyra Salon",
        category="Hair Salon",
        brand_tone=None,
        brand_instructions=None,
        forbidden_topics=[],
        preferred_phrases=[],
        sign_off=None,
        escalation_contact=None,
        language="en",
        max_chars=1500,
    )
    defaults.update(overrides)
    return GMBReplyGenerationInput(**defaults)


async def test_success_propagates_provider_model_tokens():
    a = _FakeAdapter("OPENAI", text=_GROUNDED_REPLY, prompt_tokens=31, completion_tokens=42)
    gen = RouterGMBReplyGenerator(router=_router((a, "gpt-5-mini")), max_output_tokens=400)
    out = await gen.generate(_reply_input())
    assert out.provider == "OPENAI"
    assert out.model == "gpt-5-mini"
    assert (out.prompt_tokens, out.completion_tokens) == (31, 42)
    assert out.text == _GROUNDED_REPLY


async def test_ai_self_disclosure_falls_back_exactly_once_then_succeeds():
    a = _FakeAdapter("OPENAI", text=_LEAKY_REPLY)
    b = _FakeAdapter("GEMINI", text=_GROUNDED_REPLY)
    gen = RouterGMBReplyGenerator(router=_router((a, "x"), (b, "y")), max_output_tokens=400)
    out = await gen.generate(_reply_input())
    assert out.provider == "GEMINI"
    assert out.text == _GROUNDED_REPLY


async def test_ai_self_disclosure_everywhere_raises_validation_error():
    a = _FakeAdapter("OPENAI", text=_LEAKY_REPLY)
    b = _FakeAdapter("GEMINI", text=_LEAKY_REPLY)
    gen = RouterGMBReplyGenerator(router=_router((a, "x"), (b, "y")), max_output_tokens=400)
    with pytest.raises(ProviderError) as exc:
        await gen.generate(_reply_input())
    assert exc.value.kind is AIErrorKind.VALIDATION_ERROR


async def test_safety_refusal_is_terminal_no_fallback():
    a = _FakeAdapter("OPENAI", exc=ProviderError(AIErrorKind.SAFETY_REFUSAL, provider="OPENAI"))
    b = _FakeAdapter("GEMINI", text=_GROUNDED_REPLY)
    gen = RouterGMBReplyGenerator(router=_router((a, "x"), (b, "y")), max_output_tokens=400)
    with pytest.raises(ProviderError) as exc:
        await gen.generate(_reply_input())
    assert exc.value.kind is AIErrorKind.SAFETY_REFUSAL
    assert b.calls == 0


async def test_transient_error_falls_back():
    a = _FakeAdapter("OPENAI", exc=ProviderError(AIErrorKind.RATE_LIMITED, provider="OPENAI"))
    b = _FakeAdapter("GEMINI", text=_GROUNDED_REPLY)
    gen = RouterGMBReplyGenerator(router=_router((a, "x"), (b, "y")), max_output_tokens=400)
    out = await gen.generate(_reply_input())
    assert out.provider == "GEMINI"


async def test_unsupported_offer_rejected_and_falls_back():
    a = _FakeAdapter("OPENAI", text="Thanks! Enjoy a free gift card on us.")
    b = _FakeAdapter("GEMINI", text=_GROUNDED_REPLY)
    gen = RouterGMBReplyGenerator(router=_router((a, "x"), (b, "y")), max_output_tokens=400)
    out = await gen.generate(_reply_input())
    assert out.provider == "GEMINI"
    assert "gift card" not in out.text.lower()


async def test_excessive_output_rejected():
    a = _FakeAdapter("OPENAI", text="x" * 2000)
    gen = RouterGMBReplyGenerator(router=_router((a, "x")), max_output_tokens=400)
    with pytest.raises(ProviderError) as exc:
        await gen.generate(_reply_input(max_chars=1500))
    assert exc.value.kind is AIErrorKind.VALIDATION_ERROR
