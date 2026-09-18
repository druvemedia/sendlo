"""AI-COMMON-5: `app.services.ai.provider_config` (now a thin async bridge
onto Review Service's remote provider chain, via the shared
`RemoteProviderConfigCache`) and `app.services.ai.factory.get_reply_generator`'s
three-way dispatch — pure, no DB, no real network (a fake cache stands in
for `RemoteProviderConfigCache`).

Supersedes the AI-COMMON-3 version of this file, which tested the old
env-only, single-provider `GMB_REPLY_AI_PROVIDER=xai` seam that AI-COMMON-5
replaced. In particular, still directly proves the `xai` path resolves
through GMB's bridge to a real, executable `XAIAdapter` — now sourced from
a Review-Service-shaped chain rather than one hardcoded env var.
"""

from __future__ import annotations

import pytest

from app.core.config import get_settings
from app.services.ai import provider_config
from app.services.ai.factory import _UnconfiguredGMBReplyGenerator, get_reply_generator
from app.services.ai.providers.template_reply_generator import TemplateGMBReplyGenerator
from app.services.ai.router_generator import RouterGMBReplyGenerator
from sendlo_ai import AIErrorKind, ProviderError

pytestmark = pytest.mark.asyncio


class _FakeCache:
    """Stands in for `remote_provider_config.shared_provider_config_cache`
    — returns a fixed, already-fetched raw chain with no network call."""

    def __init__(self, raw_chain):
        self._raw_chain = raw_chain

    async def get_entries(self, settings):
        from app.services.ai.remote_provider_config import _entries_from_raw

        return _entries_from_raw(settings, self._raw_chain)


def _settings(*, provider="none", openai="", gemini="", xai=""):
    return get_settings().model_copy(
        update={
            "gmb_reply_ai_provider": provider,
            "gmb_openai_api_key": openai,
            "gmb_gemini_api_key": gemini,
            "gmb_xai_api_key": xai,
        }
    )


def _chain_entry(provider: str, model: str = "m", *, enabled=True, priority=1):
    return {"provider": provider, "model": model, "enabled": enabled, "priority": priority}


def _patch_cache(monkeypatch, raw_chain):
    monkeypatch.setattr(provider_config, "shared_provider_config_cache", _FakeCache(raw_chain))


# ----------------------------------------------------------------------
# has_usable_provider / build_router — remote-chain-backed, per provider
# ----------------------------------------------------------------------
@pytest.mark.parametrize("provider", ["OPENAI", "GEMINI", "XAI"])
async def test_has_usable_provider_true_when_chain_provider_has_a_local_key(monkeypatch, provider):
    _patch_cache(monkeypatch, [_chain_entry(provider)])
    key_field = {"OPENAI": "openai", "GEMINI": "gemini", "XAI": "xai"}[provider]
    s = _settings(**{key_field: "k"})
    assert await provider_config.has_usable_provider(s) is True


@pytest.mark.parametrize("provider", ["OPENAI", "GEMINI", "XAI"])
async def test_has_usable_provider_false_without_matching_local_key(monkeypatch, provider):
    _patch_cache(monkeypatch, [_chain_entry(provider)])
    assert await provider_config.has_usable_provider(_settings()) is False


async def test_has_usable_provider_false_for_unknown_chain_provider_name(monkeypatch):
    _patch_cache(monkeypatch, [_chain_entry("MISTRAL")])
    assert await provider_config.has_usable_provider(_settings(xai="k")) is False


async def test_has_usable_provider_false_when_chain_entry_disabled(monkeypatch):
    _patch_cache(monkeypatch, [_chain_entry("XAI", enabled=False)])
    assert await provider_config.has_usable_provider(_settings(xai="k")) is False


async def test_has_usable_provider_case_insensitive_on_chain_provider_name(monkeypatch):
    _patch_cache(monkeypatch, [{"provider": "xai", "model": "m", "enabled": True, "priority": 1}])
    assert await provider_config.has_usable_provider(_settings(xai="k")) is True


# ----------------------------------------------------------------------
# build_router — the actual xAI runtime path, model/priority from the chain
# ----------------------------------------------------------------------
async def test_build_router_with_xai_in_chain_produces_a_real_xai_adapter(monkeypatch):
    _patch_cache(monkeypatch, [_chain_entry("XAI", model="grok-x")])
    s = _settings(xai="xai-dummy-key")
    router = await provider_config.build_router(s, per_provider_seconds=15.0, chain_seconds=45.0)
    assert len(router._plans) == 1
    plan = router._plans[0]
    assert plan.provider == "XAI"
    assert plan.model == "grok-x"
    assert plan.adapter.name == "XAI"
    assert "x.ai" in str(plan.adapter._client.base_url)


async def test_build_router_with_openai_in_chain_produces_a_real_openai_adapter(monkeypatch):
    _patch_cache(monkeypatch, [_chain_entry("OPENAI", model="gpt-x")])
    router = await provider_config.build_router(
        _settings(openai="sk-dummy"), per_provider_seconds=15.0, chain_seconds=45.0
    )
    assert router._plans[0].adapter.name == "OPENAI"


async def test_build_router_with_gemini_in_chain_produces_a_real_gemini_adapter(monkeypatch):
    _patch_cache(monkeypatch, [_chain_entry("GEMINI", model="gemini-x")])
    router = await provider_config.build_router(
        _settings(gemini="gem-dummy"), per_provider_seconds=15.0, chain_seconds=45.0
    )
    assert router._plans[0].adapter.name == "GEMINI"


async def test_build_router_orders_plans_by_ascending_chain_priority(monkeypatch):
    """`sendlo_ai.build_router` sorts by ascending `priority` itself
    (lower = tried first) — this proves the remote chain's `priority`
    field survives the GMB bridge and actually drives that ordering, even
    when Review Service's response lists entries out of priority order."""
    _patch_cache(
        monkeypatch,
        [_chain_entry("GEMINI", priority=2), _chain_entry("XAI", priority=1)],
    )
    s = _settings(gemini="g", xai="x")
    router = await provider_config.build_router(s, per_provider_seconds=15.0, chain_seconds=45.0)
    assert [p.provider for p in router._plans] == ["XAI", "GEMINI"]


async def test_build_router_with_xai_named_but_no_local_key_yields_no_provider_on_use(monkeypatch):
    _patch_cache(monkeypatch, [_chain_entry("XAI")])
    s = _settings(xai="")
    router = await provider_config.build_router(s, per_provider_seconds=15.0, chain_seconds=45.0)
    with pytest.raises(ProviderError) as exc:
        await router.run(system="s", user="u", max_output_tokens=10)
    assert exc.value.kind is AIErrorKind.NO_PROVIDER


# ----------------------------------------------------------------------
# factory.get_reply_generator — full three-way dispatch
# ----------------------------------------------------------------------
async def test_factory_returns_template_generator_for_template_provider(monkeypatch):
    gen = await get_reply_generator(_settings(provider="template"))
    assert isinstance(gen, TemplateGMBReplyGenerator)


async def test_factory_returns_unconfigured_generator_when_provider_is_none():
    gen = await get_reply_generator(_settings(provider="none"))
    assert isinstance(gen, _UnconfiguredGMBReplyGenerator)


async def test_unconfigured_generator_raises_not_implemented_and_makes_no_network_call():
    gen = await get_reply_generator(_settings(provider="none"))
    with pytest.raises(NotImplementedError):
        await gen.generate(None)


async def test_factory_returns_router_generator_when_remote_chain_has_a_usable_provider(monkeypatch):
    _patch_cache(monkeypatch, [_chain_entry("XAI", model="grok-x")])
    gen = await get_reply_generator(_settings(provider="remote", xai="xai-dummy-key"))
    assert isinstance(gen, RouterGMBReplyGenerator)


async def test_factory_returns_unconfigured_generator_when_remote_chain_has_no_usable_provider(
    monkeypatch,
):
    _patch_cache(monkeypatch, [_chain_entry("XAI")])
    gen = await get_reply_generator(_settings(provider="remote"))
    assert isinstance(gen, _UnconfiguredGMBReplyGenerator)


async def test_factory_never_falls_back_to_template_on_a_config_fetch_failure(monkeypatch):
    """A config-retrieval failure (no cached chain, Review Service
    unreachable) must propagate as `ExternalServiceException` — the
    factory must never catch it and silently downgrade to `template`."""
    from sendlo_shared.exceptions import ExternalServiceException

    class _FailingCache:
        async def get_entries(self, settings):
            raise ExternalServiceException("unavailable")

    monkeypatch.setattr(provider_config, "shared_provider_config_cache", _FailingCache())
    with pytest.raises(ExternalServiceException):
        await get_reply_generator(_settings(provider="remote", xai="k"))
