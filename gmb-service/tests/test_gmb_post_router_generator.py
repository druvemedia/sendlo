"""`RouterGMBPostGenerator` — the domain-abstraction implementation that
plugs `sendlo_ai.ProviderRouter` into GMB's own `GMBPostGenerator`
protocol, with structured (`json_schema`) output. Fake `ProviderAdapter`s
only (no SDK, no network). Mirrors
`test_gmb_reply_router_generator.py` (AI-COMMON-3).
"""

from __future__ import annotations

import pytest

from app.models.enums import GmbPostType
from app.services.ai.post_input import GMBPostGenerationInput
from app.services.ai.post_router_generator import RouterGMBPostGenerator
from sendlo_ai import AdapterResult, AIErrorKind, ProviderError, ProviderPlan, ProviderRouter

pytestmark = pytest.mark.asyncio

# GMB-11A.1: a developed body — a one-liner is now `insufficient_substance`.
_GOOD = {
    "title": "New winter menu",
    "body": (
        "We just launched our new winter treatments! Cold, dry air can leave hair brittle and skin tight, "
        "so this season's menu focuses on moisture and gentle care. Each treatment starts with a quick "
        "chat about how your hair and skin feel right now. Book a visit and ask the team which option "
        "suits your routine."
    ),
    "cta_text": "Book Now",
}
_LEAKY = {"title": None, "body": "As an AI language model, here is our update!", "cta_text": None}


class _FakeAdapter:
    def __init__(self, name, *, parsed=None, finish="stop", exc=None,
                 prompt_tokens=7, completion_tokens=11):
        self.name = name
        self._parsed, self._finish, self._exc = parsed, finish, exc
        self._pt, self._ct = prompt_tokens, completion_tokens
        self.calls = 0
        self.last_json_schema = None

    async def complete(self, *, model, system, user, max_output_tokens, timeout_seconds,
                       json_schema=None):
        self.calls += 1
        self.last_json_schema = json_schema
        if self._exc is not None:
            raise self._exc
        import json as _json

        return AdapterResult(
            text=_json.dumps(self._parsed or {}), parsed=self._parsed, model=model,
            prompt_tokens=self._pt, completion_tokens=self._ct,
            finish_reason=self._finish, request_id="r1",
        )


def _router(*plans):
    return ProviderRouter(
        plans=[ProviderPlan(adapter=a, model=m) for a, m in plans],
        per_provider_seconds=15.0, chain_seconds=45.0,
    )


def _post_input(**overrides) -> GMBPostGenerationInput:
    defaults = dict(
        post_type=GmbPostType.UPDATE,
        business_name="Skyra Salon",
        category="Hair Salon",
        description=None,
        brand_tone=None,
        brand_instructions=None,
        forbidden_topics=[],
        preferred_phrases=[],
        sign_off=None,
        language="en",
        topic="New winter menu",
        details=None,
        cta_text=None,
        offer_details=None,
        event_details=None,
        max_chars=1500,
    )
    defaults.update(overrides)
    return GMBPostGenerationInput(**defaults)


async def test_success_propagates_provider_model_tokens_and_requests_json_schema():
    a = _FakeAdapter("OPENAI", parsed=_GOOD, prompt_tokens=31, completion_tokens=42)
    gen = RouterGMBPostGenerator(router=_router((a, "gpt-5-mini")), max_output_tokens=400)
    out = await gen.generate(_post_input())
    assert out.provider == "OPENAI"
    assert out.model == "gpt-5-mini"
    assert (out.prompt_tokens, out.completion_tokens) == (31, 42)
    assert out.title == "New winter menu"
    assert out.body == _GOOD["body"]
    assert out.cta_text == "Book Now"
    assert a.last_json_schema is not None  # structured output was requested


async def test_ai_self_disclosure_falls_back_exactly_once_then_succeeds():
    a = _FakeAdapter("OPENAI", parsed=_LEAKY)
    b = _FakeAdapter("GEMINI", parsed=_GOOD)
    gen = RouterGMBPostGenerator(router=_router((a, "x"), (b, "y")), max_output_tokens=400)
    out = await gen.generate(_post_input())
    assert out.provider == "GEMINI"
    assert out.body == _GOOD["body"]


async def test_ai_self_disclosure_everywhere_raises_validation_error():
    a = _FakeAdapter("OPENAI", parsed=_LEAKY)
    b = _FakeAdapter("GEMINI", parsed=_LEAKY)
    gen = RouterGMBPostGenerator(router=_router((a, "x"), (b, "y")), max_output_tokens=400)
    with pytest.raises(ProviderError) as exc:
        await gen.generate(_post_input())
    assert exc.value.kind is AIErrorKind.VALIDATION_ERROR


async def test_missing_body_key_is_malformed_and_falls_back():
    a = _FakeAdapter("OPENAI", parsed={"title": "Hi", "cta_text": None})
    b = _FakeAdapter("GEMINI", parsed=_GOOD)
    gen = RouterGMBPostGenerator(router=_router((a, "x"), (b, "y")), max_output_tokens=400)
    out = await gen.generate(_post_input())
    assert out.provider == "GEMINI"


async def test_safety_refusal_is_terminal_no_fallback():
    a = _FakeAdapter("OPENAI", exc=ProviderError(AIErrorKind.SAFETY_REFUSAL, provider="OPENAI"))
    b = _FakeAdapter("GEMINI", parsed=_GOOD)
    gen = RouterGMBPostGenerator(router=_router((a, "x"), (b, "y")), max_output_tokens=400)
    with pytest.raises(ProviderError) as exc:
        await gen.generate(_post_input())
    assert exc.value.kind is AIErrorKind.SAFETY_REFUSAL
    assert b.calls == 0


async def test_transient_error_falls_back():
    a = _FakeAdapter("OPENAI", exc=ProviderError(AIErrorKind.RATE_LIMITED, provider="OPENAI"))
    b = _FakeAdapter("GEMINI", parsed=_GOOD)
    gen = RouterGMBPostGenerator(router=_router((a, "x"), (b, "y")), max_output_tokens=400)
    out = await gen.generate(_post_input())
    assert out.provider == "GEMINI"


async def test_unsupported_offer_rejected_and_falls_back():
    a = _FakeAdapter("OPENAI", parsed={"title": None, "body": "Enjoy a 20% discount today!", "cta_text": None})
    b = _FakeAdapter("GEMINI", parsed=_GOOD)
    gen = RouterGMBPostGenerator(router=_router((a, "x"), (b, "y")), max_output_tokens=400)
    out = await gen.generate(_post_input())
    assert out.provider == "GEMINI"
    assert "discount" not in out.body.lower()


async def test_excessive_output_rejected():
    a = _FakeAdapter("OPENAI", parsed={"title": None, "body": "x" * 2000, "cta_text": None})
    gen = RouterGMBPostGenerator(router=_router((a, "x")), max_output_tokens=400)
    with pytest.raises(ProviderError) as exc:
        await gen.generate(_post_input(max_chars=1500))
    assert exc.value.kind is AIErrorKind.VALIDATION_ERROR


async def test_optional_title_and_cta_can_be_none():
    a = _FakeAdapter("OPENAI", parsed={"title": None, "body": _GOOD["body"], "cta_text": None})
    gen = RouterGMBPostGenerator(router=_router((a, "x")), max_output_tokens=400)
    out = await gen.generate(_post_input())
    assert out.title is None
    assert out.cta_text is None
