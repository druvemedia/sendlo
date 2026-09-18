"""AI-COMMON-4: `app.services.ai.post_provider_config` (the GMB env-only
provider-selection seam for post generation) and
`app.services.ai.post_factory.get_post_generator`'s three-way dispatch —
pure, no DB, no network.

Mirrors `test_gmb_reply_provider_config.py`, added proactively this phase
(rather than as a later pre-commit-verification patch, per the lesson from
AI-COMMON-3) — in particular, directly proves the `xai` path resolves
through GMB's post seam to a real, executable `XAIAdapter`, not just
through `ai-lib`'s own adapter-factory tests or the reply seam's tests.
"""

from __future__ import annotations

import pytest

from app.core.config import get_settings
from app.services.ai.post_factory import _UnconfiguredGMBPostGenerator, get_post_generator
from app.services.ai.post_provider_config import api_key_for, build_router, has_usable_provider
from app.services.ai.post_router_generator import RouterGMBPostGenerator
from app.services.ai.providers.template_post_generator import TemplateGMBPostGenerator
from sendlo_ai import AIErrorKind, ProviderError


def _settings(*, provider="none", model="", openai="", gemini="", xai=""):
    return get_settings().model_copy(
        update={
            "gmb_post_ai_provider": provider,
            "gmb_post_ai_model": model,
            "gmb_openai_api_key": openai,
            "gmb_gemini_api_key": gemini,
            "gmb_xai_api_key": xai,
        }
    )


# ----------------------------------------------------------------------
# api_key_for — exact mapping (shared GMB_*_API_KEY credentials)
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
# post_factory.get_post_generator — full three-way dispatch
# ----------------------------------------------------------------------
def test_factory_returns_template_generator_by_default():
    gen = get_post_generator(_settings(provider="template"))
    assert isinstance(gen, TemplateGMBPostGenerator)


def test_factory_returns_router_generator_when_xai_is_configured():
    gen = get_post_generator(_settings(provider="xai", model="grok-x", xai="xai-dummy-key"))
    assert isinstance(gen, RouterGMBPostGenerator)


def test_factory_returns_unconfigured_generator_when_provider_is_none():
    gen = get_post_generator(_settings(provider="none"))
    assert isinstance(gen, _UnconfiguredGMBPostGenerator)


@pytest.mark.asyncio
async def test_unconfigured_generator_raises_not_implemented_and_makes_no_network_call():
    gen = get_post_generator(_settings(provider="none"))
    with pytest.raises(NotImplementedError):
        await gen.generate(None)


def test_factory_returns_unconfigured_generator_when_provider_named_but_no_key():
    gen = get_post_generator(_settings(provider="xai"))
    assert isinstance(gen, _UnconfiguredGMBPostGenerator)


def test_post_and_reply_settings_are_independent():
    """AI-COMMON-4's provider selection must not accidentally read
    AI-COMMON-3's reply-specific settings field, or vice versa."""
    s = get_settings().model_copy(
        update={
            "gmb_reply_ai_provider": "xai",
            "gmb_xai_api_key": "k",
            "gmb_post_ai_provider": "template",
        }
    )
    # Post generation stays on template even though reply is configured
    # for a real provider — the two seams are independently selected.
    gen = get_post_generator(s)
    assert isinstance(gen, TemplateGMBPostGenerator)
