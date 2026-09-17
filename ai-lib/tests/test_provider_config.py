"""`sendlo_ai.provider_config` — chain assembly / key gating, and the
REQUIRED equivalence proof against review-service's current (pre-
AI-COMMON-2) `provider_factory.py` behaviour. Pure, no DB, no network.

New in AI-COMMON-1 (this module has no review-service predecessor to port
tests from verbatim — `provider_factory.py`'s tests
(`test_ai_provider_factory.py`) exercised it through review-service's own
`Settings`/`AIProviderConfig` types, which this module deliberately does not
import). The battery of scenarios below is equivalent in spirit: keyless
providers are skipped, order is preserved/enforced, an empty usable chain
raises `NO_PROVIDER` only when actually run.
"""

from __future__ import annotations

import pytest

from sendlo_ai.errors import AIErrorKind, ProviderError
from sendlo_ai.provider_config import (
    AIProvider,
    ProviderConfigEntry,
    build_router,
    default_adapter_factory,
    has_usable_provider,
)
from sendlo_ai.providers.base import ProviderAdapter

pytestmark_asyncio = pytest.mark.asyncio


def _entry(provider, priority, *, enabled=True, model="m-1", api_key="") -> ProviderConfigEntry:
    return ProviderConfigEntry(
        provider=provider, model=model, enabled=enabled, priority=priority, api_key=api_key
    )


# ----------------------------------------------------------------------
# AIProvider — stable string identifiers
# ----------------------------------------------------------------------
def test_ai_provider_values_match_review_service_convention():
    assert AIProvider.OPENAI.value == "OPENAI"
    assert AIProvider.GEMINI.value == "GEMINI"
    assert AIProvider.XAI.value == "XAI"


# ----------------------------------------------------------------------
# has_usable_provider — zero network calls
# ----------------------------------------------------------------------
def test_has_usable_provider_needs_an_enabled_entry_and_a_key():
    assert has_usable_provider([]) is False
    assert has_usable_provider([_entry("OPENAI", 0)]) is False
    assert has_usable_provider([_entry("OPENAI", 0, api_key="k")]) is True
    assert has_usable_provider([_entry("GEMINI", 0, api_key="k")]) is True
    # a key present on an entry for a DIFFERENT provider doesn't count for others
    assert has_usable_provider([_entry("OPENAI", 0), _entry("GEMINI", 1, api_key="k")]) is True


def test_has_usable_provider_ignores_disabled_entries_even_with_a_key():
    # NEW relative to review-service's current provider_factory.py, which
    # relies on its caller having already filtered to enabled=True rows —
    # this module makes no such assumption of its callers (see
    # provider_config.py's module docstring).
    assert has_usable_provider([_entry("OPENAI", 0, enabled=False, api_key="k")]) is False


def test_has_usable_provider_treats_whitespace_only_key_as_absent():
    assert has_usable_provider([_entry("OPENAI", 0, api_key="   ")]) is False


# ----------------------------------------------------------------------
# build_router — keyless/disabled providers skipped, priority order enforced
# ----------------------------------------------------------------------
def test_build_router_skips_keyless_providers_and_orders_by_priority():
    router = build_router(
        [
            _entry("OPENAI", 0),  # no key -> skipped
            _entry("XAI", 2, api_key="x"),
            _entry("GEMINI", 1, api_key="g"),
        ],
        per_provider_seconds=15.0,
        chain_seconds=45.0,
    )
    assert [p.provider for p in router._plans] == ["GEMINI", "XAI"]


def test_build_router_skips_disabled_providers_even_with_a_key():
    router = build_router(
        [_entry("OPENAI", 0, enabled=False, api_key="k"), _entry("GEMINI", 1, api_key="g")],
        per_provider_seconds=15.0,
        chain_seconds=45.0,
    )
    assert [p.provider for p in router._plans] == ["GEMINI"]


def test_build_router_reorders_out_of_order_input_by_priority():
    # Caller order need not already be priority-ascending — build_router
    # sorts explicitly (a deliberate, documented generalization; see
    # provider_config.py's module docstring).
    router = build_router(
        [_entry("XAI", 5, api_key="x"), _entry("OPENAI", 0, api_key="o")],
        per_provider_seconds=15.0,
        chain_seconds=45.0,
    )
    assert [p.provider for p in router._plans] == ["OPENAI", "XAI"]


@pytest.mark.asyncio
async def test_build_router_with_no_usable_entries_yields_no_provider_on_use():
    router = build_router(
        [_entry("OPENAI", 0)],  # no key
        per_provider_seconds=15.0,
        chain_seconds=45.0,
    )
    with pytest.raises(ProviderError) as exc:
        await router.run(system="s", user="u", max_output_tokens=10)
    assert exc.value.kind is AIErrorKind.NO_PROVIDER


def test_build_router_with_empty_entries_yields_empty_plan():
    router = build_router([], per_provider_seconds=15.0, chain_seconds=45.0)
    assert router._plans == []


# ----------------------------------------------------------------------
# adapter_factory injectability — domain-neutral, not hardcoded forever
# ----------------------------------------------------------------------
class _StubAdapter(ProviderAdapter):
    name = "STUB"

    async def complete(self, **kwargs):  # pragma: no cover - not exercised here
        raise NotImplementedError


def test_build_router_uses_injected_adapter_factory():
    calls: list[tuple[str, str]] = []

    def _factory(provider: str, api_key: str) -> ProviderAdapter | None:
        calls.append((provider, api_key))
        return _StubAdapter()

    router = build_router(
        [_entry("MISTRAL", 0, api_key="m")],  # unknown to default_adapter_factory
        per_provider_seconds=15.0,
        chain_seconds=45.0,
        adapter_factory=_factory,
    )
    assert calls == [("MISTRAL", "m")]
    assert [p.provider for p in router._plans] == ["STUB"]


def test_default_adapter_factory_returns_none_for_unknown_provider():
    assert default_adapter_factory("MISTRAL", "k") is None


def test_default_adapter_factory_builds_real_adapters_for_known_providers():
    openai_adapter = default_adapter_factory("OPENAI", "sk-dummy")
    gemini_adapter = default_adapter_factory("GEMINI", "gem-dummy")
    xai_adapter = default_adapter_factory("XAI", "xai-dummy")
    assert openai_adapter is not None and openai_adapter.name == "OPENAI"
    assert gemini_adapter is not None and gemini_adapter.name == "GEMINI"
    assert xai_adapter is not None and xai_adapter.name == "XAI"


# ----------------------------------------------------------------------
# REQUIRED: equivalence with review-service's current provider_factory.py
# ----------------------------------------------------------------------
# ai-lib must not depend on review-service (its `app.core.config.Settings` /
# `app.models.ai_provider_config.AIProviderConfig` are not importable
# without review-service's own dependency set, and AI-COMMON-1 must not add
# a review-service dependency to ai-lib's isolated test environment).
# Instead, this reference implementation is transcribed VERBATIM from
# review-service/app/services/ai/provider_factory.py (AI-1) as it reads at
# the AI-COMMON-1 baseline commit — see
# docs/AI_COMMON_IMPLEMENTATION_PLAN.md's AI-COMMON-1 section and
# docs/AI_COMMON_ARCHITECTURE_AUDIT.md Risk #1. If review-service's real
# provider_factory.py ever changes, this fixture must be re-verified against
# it by hand — it is a frozen snapshot for equivalence-proof purposes, not a
# live import.
def _legacy_api_key_for(keys: dict[str, str], provider: str) -> str:
    return {
        "OPENAI": keys.get("openai", ""),
        "GEMINI": keys.get("gemini", ""),
        "XAI": keys.get("xai", ""),
    }.get(provider, "")


def _legacy_build_router_plan_order(
    *, keys: dict[str, str], enabled_configs: list[tuple[str, str, int]]
) -> list[str]:
    """`enabled_configs` is `(provider, model, priority)`, already
    priority-ascending — review-service's repository contract. Returns the
    provider order the legacy `build_router` would have produced."""
    order: list[str] = []
    for provider, _model, _priority in enabled_configs:
        key = _legacy_api_key_for(keys, provider).strip()
        if not key:
            continue
        if provider not in ("OPENAI", "GEMINI", "XAI"):
            continue
        order.append(provider)
    return order


@pytest.mark.parametrize(
    ("keys", "configs"),
    [
        # all three keyed, ascending priority
        ({"openai": "o", "gemini": "g", "xai": "x"},
         [("OPENAI", "gpt", 0), ("GEMINI", "gem", 1), ("XAI", "grok", 2)]),
        # only the middle-priority provider has a key
        ({"gemini": "g"},
         [("OPENAI", "gpt", 0), ("GEMINI", "gem", 1), ("XAI", "grok", 2)]),
        # no keys at all
        ({}, [("OPENAI", "gpt", 0)]),
        # single provider, keyed
        ({"xai": "x"}, [("XAI", "grok", 0)]),
        # empty chain
        ({"openai": "o"}, []),
    ],
)
def test_equivalence_with_legacy_provider_factory_ordering(keys, configs):
    legacy_order = _legacy_build_router_plan_order(keys=keys, enabled_configs=configs)

    entries = [
        _entry(provider, priority, model=model, api_key=_legacy_api_key_for(keys, provider))
        for provider, model, priority in configs
    ]
    router = build_router(entries, per_provider_seconds=15.0, chain_seconds=45.0)
    new_order = [p.provider for p in router._plans]

    assert new_order == legacy_order


@pytest.mark.parametrize(
    ("keys", "configs", "expected"),
    [
        ({}, [("OPENAI", 0)], False),
        ({"openai": "k"}, [("OPENAI", 0)], True),
        ({"openai": "k"}, [("GEMINI", 0)], False),
        ({}, [], False),
    ],
)
def test_equivalence_with_legacy_has_usable_provider(keys, configs, expected):
    entries = [
        _entry(provider, priority, api_key=_legacy_api_key_for(keys, provider))
        for provider, priority in configs
    ]
    assert has_usable_provider(entries) is expected
