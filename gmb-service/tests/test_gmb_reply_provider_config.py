"""AI-COMMON-3: `app.services.ai.provider_config` (the GMB env-only
provider-selection seam) and `app.services.ai.factory.get_reply_generator`'s
three-way dispatch — pure, no DB, no network.

Added during pre-commit verification: the original AI-COMMON-3 test suite
covered ai-lib's own OPENAI/GEMINI/XAI adapter-factory dispatch
(`ai-lib/tests/test_provider_config.py`) and GMB's domain generation flow,
but had zero direct coverage of GMB's OWN seam correctly mapping
`GMB_REPLY_AI_PROVIDER` + `GMB_*_API_KEY` into a `sendlo_ai.ProviderRouter`
— in particular, nothing proved the `xai` path specifically resolves to a
real, executable `XAIAdapter` through GMB's bridge rather than silently
falling through to the unconfigured stub. This file closes that gap.
"""

from __future__ import annotations

import pytest

from app.core.config import get_settings
from app.services.ai.factory import _UnconfiguredGMBReplyGenerator, get_reply_generator
from app.services.ai.provider_config import api_key_for, build_router, has_usable_provider
from app.services.ai.providers.template_reply_generator import TemplateGMBReplyGenerator
from app.services.ai.router_generator import RouterGMBReplyGenerator
from sendlo_ai import AIErrorKind, ProviderError


def _settings(*, provider="none", model="", openai="", gemini="", xai=""):
    return get_settings().model_copy(
        update={
            "gmb_reply_ai_provider": provider,
            "gmb_reply_ai_model": model,
            "gmb_openai_api_key": openai,
            "gmb_gemini_api_key": gemini,
            "gmb_xai_api_key": xai,
        }
    )


# ----------------------------------------------------------------------
# api_key_for — exact mapping
# ----------------------------------------------------------------------
def test_api_key_for_maps_each_provider():
    s = _settings(openai="o", gemini="g", xai="x")
    assert api_key_for(s, "OPENAI") == "o"
    assert api_key_for(s, "GEMINI") == "g"
    assert api_key_for(s, "XAI") == "x"
    assert api_key_for(s, "MISTRAL") == ""


# ----------------------------------------------------------------------
# has_usable_provider
# ----------------------------------------------------------------------
@pytest.mark.parametrize("provider", ["openai", "gemini", "xai"])
def test_has_usable_provider_true_when_named_provider_has_a_key(provider):
    s = _settings(provider=provider, **{provider: "k"})
    assert has_usable_provider(s) is True


@pytest.mark.parametrize("provider", ["openai", "gemini", "xai"])
def test_has_usable_provider_false_without_matching_key(provider):
    s = _settings(provider=provider)
    assert has_usable_provider(s) is False


def test_has_usable_provider_false_for_unknown_provider_name():
    s = _settings(provider="mistral", xai="k")
    assert has_usable_provider(s) is False


def test_provider_name_is_case_insensitive():
    s = _settings(provider="XAI", xai="k")
    assert has_usable_provider(s) is True


# ----------------------------------------------------------------------
# build_router — the actual xAI runtime path
# ----------------------------------------------------------------------
def test_build_router_with_xai_configured_produces_a_real_xai_adapter():
    s = _settings(provider="xai", model="grok-x", xai="xai-dummy-key")
    router = build_router(s, per_provider_seconds=15.0, chain_seconds=45.0)
    assert len(router._plans) == 1
    plan = router._plans[0]
    assert plan.provider == "XAI"
    assert plan.model == "grok-x"
    assert plan.adapter.name == "XAI"
    assert "x.ai" in str(plan.adapter._client.base_url)


def test_build_router_with_openai_configured_produces_a_real_openai_adapter():
    s = _settings(provider="openai", model="gpt-x", openai="sk-dummy")
    router = build_router(s, per_provider_seconds=15.0, chain_seconds=45.0)
    assert router._plans[0].adapter.name == "OPENAI"


def test_build_router_with_gemini_configured_produces_a_real_gemini_adapter():
    s = _settings(provider="gemini", model="gemini-x", gemini="gem-dummy")
    router = build_router(s, per_provider_seconds=15.0, chain_seconds=45.0)
    assert router._plans[0].adapter.name == "GEMINI"


@pytest.mark.asyncio
async def test_build_router_with_xai_named_but_no_key_yields_no_provider_on_use():
    s = _settings(provider="xai", xai="")
    router = build_router(s, per_provider_seconds=15.0, chain_seconds=45.0)
    with pytest.raises(ProviderError) as exc:
        await router.run(system="s", user="u", max_output_tokens=10)
    assert exc.value.kind is AIErrorKind.NO_PROVIDER


# ----------------------------------------------------------------------
# factory.get_reply_generator — full three-way dispatch
# ----------------------------------------------------------------------
def test_factory_returns_template_generator_by_default():
    gen = get_reply_generator(_settings(provider="template"))
    assert isinstance(gen, TemplateGMBReplyGenerator)


def test_factory_returns_router_generator_when_xai_is_configured():
    gen = get_reply_generator(_settings(provider="xai", model="grok-x", xai="xai-dummy-key"))
    assert isinstance(gen, RouterGMBReplyGenerator)


def test_factory_returns_unconfigured_generator_when_provider_is_none():
    gen = get_reply_generator(_settings(provider="none"))
    assert isinstance(gen, _UnconfiguredGMBReplyGenerator)


@pytest.mark.asyncio
async def test_unconfigured_generator_raises_not_implemented_and_makes_no_network_call():
    gen = get_reply_generator(_settings(provider="none"))
    with pytest.raises(NotImplementedError):
        await gen.generate(None)


def test_factory_returns_unconfigured_generator_when_provider_named_but_no_key():
    gen = get_reply_generator(_settings(provider="xai"))
    assert isinstance(gen, _UnconfiguredGMBReplyGenerator)
