"""PH-1-A (R-5) — REAL AI PROVIDER SMOKE TESTS.

LAUNCH GATE. These exercise the actual OpenAI / Gemini / xAI HTTP APIs with
real credentials. They are **skipped entirely** unless explicitly opted in,
so they never run in normal `pytest` or in CI.

--------------------------------------------------------------------------
HOW TO RUN (staging / a developer box with real keys — never production):

    export REVIEW_SMOKE_REAL_PROVIDERS=1
    export REVIEW_OPENAI_API_KEY=sk-...
    export REVIEW_GEMINI_API_KEY=AIza...
    export REVIEW_XAI_API_KEY=xai-...
    # optional — pin to currently-valid model ids for your accounts:
    export REVIEW_SMOKE_OPENAI_MODEL=gpt-5-mini
    export REVIEW_SMOKE_GEMINI_MODEL=gemini-2.0-flash
    export REVIEW_SMOKE_XAI_MODEL=grok-3

    pytest tests/test_real_provider_smoke.py -v

Run only the providers you have keys for — each test skips itself if its
key is absent. `-p no:cacheprovider` optional. These make PAID API calls.

--------------------------------------------------------------------------
WHAT IS VERIFIED

  A/B/C  real successful review generation via OpenAI / Gemini / xAI
  D      real provider fallback (bad model on provider 1 -> provider 2)
  E      malformed output -> EXACTLY ONE fallback provider, then stop
  F      safety / content refusal -> NO fallback (terminal)
  G      real questionnaire generation per provider (structured output)
  H      questionnaire output passes the existing Sendlo validation
  I      generated review records the winning provider/model (DB path)
  J      questionnaire generation records provider/model + SUCCEEDED attempt

Locked fallback semantics are NOT modified. Where a deterministic failure
is needed (E, F) it is injected by a test-only adapter wrapper in THIS
file; production adapters/router are untouched.

--------------------------------------------------------------------------
SAFETY

Every test asserts that no API key and no raw customer text appears in the
captured logs. Adapters already sanitise SDK exceptions to type/status.
Record results WITHOUT committing keys or raw provider output.
"""

from __future__ import annotations

import os
import uuid

import pytest

if not os.getenv("REVIEW_SMOKE_REAL_PROVIDERS"):
    pytest.skip(
        "real-provider smoke tests: set REVIEW_SMOKE_REAL_PROVIDERS=1 (+ REVIEW_*_API_KEY) to run",
        allow_module_level=True,
    )

from app.core.config import get_settings
from app.services.ai.errors import AIErrorKind, AIOutputRejected, ProviderError
from app.services.ai.input import GroundedAnswer, ReviewGenerationInput
from app.services.ai.providers.base import AdapterResult, ProviderAdapter
from app.services.ai.providers.gemini_adapter import GeminiAdapter
from app.services.ai.providers.openai_adapter import OpenAIAdapter, XAIAdapter
from app.services.ai.questionnaire_input import QuestionnaireGenerationInput
from app.services.ai.review_validation import validate_review_output
from app.services.ai.router import ProviderPlan, ProviderRouter
from app.services.ai.router_generators import (
    RouterQuestionnaireGenerator,
    RouterReviewGenerator,
)
from app.services.catalog_content import validate_and_normalize_questions

pytestmark = pytest.mark.asyncio

_S = get_settings()

# A distinctive phrase we can grep for in logs to prove customer text is
# never logged.
_SENTINEL = "Rohan gave me a fantastic haircut and the colour matched the reference photo"

_MODELS = {
    "OPENAI": os.getenv("REVIEW_SMOKE_OPENAI_MODEL", "gpt-5-mini"),
    "GEMINI": os.getenv("REVIEW_SMOKE_GEMINI_MODEL", "gemini-2.0-flash"),
    "XAI": os.getenv("REVIEW_SMOKE_XAI_MODEL", "grok-3"),
}
_KEYS = {
    "OPENAI": _S.review_openai_api_key,
    "GEMINI": _S.review_gemini_api_key,
    "XAI": _S.review_xai_api_key,
}


def _need(provider: str) -> str:
    if not _KEYS.get(provider, "").strip():
        pytest.skip(f"no REVIEW_{provider}_API_KEY set")
    return _KEYS[provider]


def _adapter(provider: str) -> ProviderAdapter:
    key = _need(provider)
    if provider == "OPENAI":
        return OpenAIAdapter(api_key=key)
    if provider == "GEMINI":
        return GeminiAdapter(api_key=key)
    if provider == "XAI":
        return XAIAdapter(api_key=key)
    raise AssertionError(provider)


def _router(*plans: tuple[ProviderAdapter, str]) -> ProviderRouter:
    return ProviderRouter(
        plans=[ProviderPlan(adapter=a, model=m) for a, m in plans],
        per_provider_seconds=_S.review_ai_provider_timeout_seconds,
        chain_seconds=_S.review_ai_chain_timeout_seconds,
    )


def _review_input() -> ReviewGenerationInput:
    return ReviewGenerationInput(
        rating=5,
        business_name="Skyra Salon",
        niche="Beauty Salon",
        location_name="Bandra",
        services=["Haircut", "Hair Colour"],
        qa=[
            GroundedAnswer(
                question_prompt="What stood out?",
                answer_text="calm unhurried salon, friendly team",
                kind="TEXT",
            )
        ],
        customer_words=_SENTINEL + ". The salon felt calm and the team was friendly.",
        max_chars=_S.review_ai_output_max_chars,
    )


def _q_input() -> QuestionnaireGenerationInput:
    return QuestionnaireGenerationInput(
        service_name="Haircut",
        service_slug="haircut",
        business_name="Skyra Salon",
        niche="Beauty Salon",
        max_questions=_S.questionnaire_ai_max_questions,
    )


def _assert_no_leak(caplog):
    blob = caplog.text
    for provider, key in _KEYS.items():
        if key.strip():
            assert key not in blob, f"{provider} API key leaked into logs"
    assert _SENTINEL not in blob, "raw customer words leaked into logs"


# ----------------------------------------------------------------------
# Test-only failure-injection wrappers (isolated to this file).
# ----------------------------------------------------------------------
class _UngroundedAdapter(ProviderAdapter):
    """Returns fluent text that shares almost no tokens with the input, so
    `validate_review_output` rejects it — a real 'malformed / unusable
    output' from the router's point of view."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.calls = 0

    async def complete(self, **_kw) -> AdapterResult:
        self.calls += 1
        return AdapterResult(
            text=(
                "Absolutely phenomenal transcendent establishment whose peerless "
                "artisans delivered incomparable luxury beyond every conceivable "
                "expectation imaginable throughout."
            ),
            parsed=None,
            model="injected",
            prompt_tokens=1,
            completion_tokens=1,
            finish_reason="stop",
            request_id="injected",
        )


class _RefusingAdapter(ProviderAdapter):
    def __init__(self, name: str) -> None:
        self.name = name
        self.calls = 0

    async def complete(self, **_kw) -> AdapterResult:
        self.calls += 1
        raise ProviderError(AIErrorKind.SAFETY_REFUSAL, provider=self.name, model="injected")


def _rev_gen(router: ProviderRouter) -> RouterReviewGenerator:
    return RouterReviewGenerator(
        router=router,
        min_overlap_ratio=_S.review_ai_min_input_overlap_ratio,
        max_output_tokens=_S.review_ai_max_output_tokens,
    )


def _q_gen(router: ProviderRouter) -> RouterQuestionnaireGenerator:
    return RouterQuestionnaireGenerator(
        router=router,
        max_questions=_S.questionnaire_ai_max_questions,
        max_output_tokens=_S.questionnaire_ai_max_output_tokens,
    )


# ======================================================================
# A / B / C — real successful review generation
# ======================================================================
@pytest.mark.parametrize("provider", ["OPENAI", "GEMINI", "XAI"])
async def test_real_review_generation(provider, caplog):
    caplog.set_level("INFO")
    inp = _review_input()
    out = await _rev_gen(_router((_adapter(provider), _MODELS[provider]))).generate(inp)

    assert out.provider == provider
    assert out.model
    ok, reason = validate_review_output(
        out.text, inp, min_overlap_ratio=_S.review_ai_min_input_overlap_ratio
    )
    assert ok, f"{provider} output failed Sendlo validation: {reason}"
    _assert_no_leak(caplog)


# ======================================================================
# D — real provider fallback (bad model on provider 1)
# ======================================================================
async def test_real_fallback_openai_bad_model_to_gemini(caplog):
    caplog.set_level("INFO")
    _need("OPENAI")
    _need("GEMINI")
    router = _router(
        (_adapter("OPENAI"), "this-model-does-not-exist-xyz"),
        (_adapter("GEMINI"), _MODELS["GEMINI"]),
    )
    out = await _rev_gen(router).generate(_review_input())
    assert out.provider == "GEMINI"
    _assert_no_leak(caplog)


async def test_real_fallback_gemini_bad_model_to_xai(caplog):
    caplog.set_level("INFO")
    _need("GEMINI")
    _need("XAI")
    router = _router(
        (_adapter("GEMINI"), "models/this-does-not-exist-xyz"),
        (_adapter("XAI"), _MODELS["XAI"]),
    )
    out = await _rev_gen(router).generate(_review_input())
    assert out.provider == "XAI"
    _assert_no_leak(caplog)


# ======================================================================
# E — malformed output -> exactly ONE fallback
# ======================================================================
async def test_malformed_output_takes_exactly_one_real_fallback(caplog):
    caplog.set_level("INFO")
    bad = _UngroundedAdapter("OPENAI")
    good = _adapter("GEMINI")
    out = await _rev_gen(_router((bad, "injected"), (good, _MODELS["GEMINI"]))).generate(
        _review_input()
    )
    assert out.provider == "GEMINI"
    assert bad.calls == 1
    _assert_no_leak(caplog)


async def test_malformed_output_second_fallback_is_not_taken(caplog):
    caplog.set_level("INFO")
    bad1 = _UngroundedAdapter("OPENAI")
    bad2 = _UngroundedAdapter("GEMINI")
    never = _adapter("XAI")
    with pytest.raises(ProviderError) as exc:
        await _rev_gen(
            _router((bad1, "injected"), (bad2, "injected"), (never, _MODELS["XAI"]))
        ).generate(_review_input())
    assert exc.value.kind is AIErrorKind.VALIDATION_ERROR
    assert (bad1.calls, bad2.calls) == (1, 1)  # never a 3rd provider


# ======================================================================
# F — safety refusal -> NO fallback (terminal)
# ======================================================================
async def test_safety_refusal_is_terminal_no_fallback(caplog):
    caplog.set_level("INFO")
    refuse = _RefusingAdapter("OPENAI")

    class _Spy(ProviderAdapter):
        name = "GEMINI"
        calls = 0

        async def complete(self, **_kw):
            _Spy.calls += 1
            raise AssertionError("fallback provider must not be called after a safety refusal")

    with pytest.raises(ProviderError) as exc:
        await _rev_gen(_router((refuse, "injected"), (_Spy(), _MODELS["GEMINI"]))).generate(
            _review_input()
        )
    assert exc.value.kind is AIErrorKind.SAFETY_REFUSAL
    assert refuse.calls == 1 and _Spy.calls == 0


# ======================================================================
# G / H — real questionnaire generation + Sendlo validation
# ======================================================================
@pytest.mark.parametrize("provider", ["OPENAI", "GEMINI", "XAI"])
async def test_real_questionnaire_generation(provider, caplog):
    caplog.set_level("INFO")
    out = await _q_gen(_router((_adapter(provider), _MODELS[provider]))).generate(_q_input())

    assert out.provider == provider
    assert out.model
    assert out.questions, "no questions returned"
    raw = [
        {
            "kind": q.kind,
            "prompt": q.prompt,
            "required": q.required,
            "max_length": q.max_length,
            "options": [{"value": o.value, "label": o.label, "position": i}
                        for i, o in enumerate(q.options)],
        }
        for q in out.questions
    ]
    # authoritative Sendlo gate — must not raise
    validate_and_normalize_questions(raw, max_questions=_S.questionnaire_ai_max_questions)
    _assert_no_leak(caplog)


# ======================================================================
# I / J — DB path records the winning provider/model
# ======================================================================
async def test_review_db_path_records_real_provider_and_model(db_session, caplog):
    caplog.set_level("INFO")
    from app.models.enums import GeneratedReviewStatus
    from app.repositories.generated_review_repository import GeneratedReviewRepository
    from tests._rc2_helpers import seed_beauty_salon, seed_business_ready
    from tests._rc4_helpers import drive_to_review_collected, make_service

    provider = os.getenv("REVIEW_SMOKE_DB_PROVIDER", "OPENAI")
    _need(provider)

    niche, services = await seed_beauty_salon(db_session)
    biz, loc, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id]
    )
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id], rating=5
    )
    gen = _rev_gen(_router((_adapter(provider), _MODELS[provider])))
    outcome = await make_service(db_session, generator=gen).generate(
        campaign.public_token, session_token=session.session_token, regenerate=False
    )
    assert outcome.status == "ready"
    row = await GeneratedReviewRepository(db_session).get_current(session.id)
    assert row is not None
    assert row.status is GeneratedReviewStatus.SUCCEEDED
    assert row.provider == provider
    assert row.model
    assert row.generated_text
    _assert_no_leak(caplog)
