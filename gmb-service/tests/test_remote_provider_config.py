"""AI-COMMON-5 / FIX-A: `RemoteProviderConfigCache` and `_entries_from_raw`
— the shared, process-local TTL cache both GMB Review-Reply AI and GMB
Post AI consume. Pure unit tests against a fake `ReviewServiceClient` (no
real HTTP, no DB) — verifies cache hit/expiry, bounded stale-serve-on-
failure, fail-closed-when-never-fetched, fail-closed-once-too-stale, and
the config-vs-credential mapping.

FIX-A note: unless a test is specifically about the bounded-stale
boundary, `_cache()` below defaults `max_stale_seconds` to a value far
larger than any TTL used in this file, so those tests exercise the same
"serve stale forever within policy" path as before FIX-A without needing
to know about the new bound.
"""

from __future__ import annotations

import pytest

from app.core.config import get_settings
from app.services.ai.remote_provider_config import (
    RemoteProviderConfigCache,
    _entries_from_raw,
    api_key_for,
)
from sendlo_shared.exceptions import ExternalServiceException

# Deliberately no module-level `pytestmark = pytest.mark.asyncio` — this
# file mixes sync unit tests (`_entries_from_raw`/`api_key_for`, and the
# zero-network-call `peek_usable`/`has_any_cached_chain` checks) with
# genuinely async cache tests; each async test below carries its own
# `@pytest.mark.asyncio` instead.

_LARGE_MAX_STALE = 1_000_000.0


def _cache(client, *, ttl_seconds: float, max_stale_seconds: float = _LARGE_MAX_STALE):
    return RemoteProviderConfigCache(
        client=client, ttl_seconds=ttl_seconds, max_stale_seconds=max_stale_seconds
    )


class _FakeClient:
    """Returns queued responses in order; `None` simulates a failed call
    (matches `ReviewServiceClient.get_effective_providers`'s own
    never-raises, return-`None`-on-failure contract)."""

    def __init__(self, *responses):
        self._responses = list(responses)
        self.call_count = 0

    async def get_effective_providers(self):
        self.call_count += 1
        return self._responses[self.call_count - 1]


def _settings(**overrides):
    return get_settings().model_copy(
        update={
            "gmb_openai_api_key": "sk-openai",
            "gmb_gemini_api_key": "sk-gemini",
            "gmb_xai_api_key": "sk-xai",
            **overrides,
        }
    )


_CHAIN = [
    {"provider": "OPENAI", "model": "gpt-x", "enabled": True, "priority": 1},
    {"provider": "XAI", "model": "grok-x", "enabled": True, "priority": 2},
]


# ----------------------------------------------------------------------
# api_key_for / _entries_from_raw — config-vs-credential mapping
# ----------------------------------------------------------------------
def test_api_key_for_maps_each_known_provider():
    s = _settings()
    assert api_key_for(s, "OPENAI") == "sk-openai"
    assert api_key_for(s, "GEMINI") == "sk-gemini"
    assert api_key_for(s, "XAI") == "sk-xai"
    assert api_key_for(s, "MISTRAL") == ""


def test_entries_from_raw_preserves_order_and_maps_local_keys():
    entries = _entries_from_raw(_settings(), _CHAIN)
    assert [e.provider for e in entries] == ["OPENAI", "XAI"]
    assert entries[0].model == "gpt-x"
    assert entries[0].api_key == "sk-openai"
    assert entries[1].api_key == "sk-xai"


def test_entries_from_raw_never_carries_a_key_from_the_raw_payload():
    """Even if Review Service's response somehow carried an `api_key`
    field, it must never be used — the local `GMB_*_API_KEY` is the only
    source. Defends the config-vs-credential separation at this layer."""
    raw = [{"provider": "OPENAI", "model": "gpt-x", "enabled": True, "priority": 1, "api_key": "stolen-key"}]
    entries = _entries_from_raw(_settings(), raw)
    assert entries[0].api_key == "sk-openai"


def test_entries_from_raw_drops_unknown_provider_names():
    raw = [{"provider": "MISTRAL", "model": "m", "enabled": True, "priority": 1}, *_CHAIN]
    entries = _entries_from_raw(_settings(), raw)
    assert [e.provider for e in entries] == ["OPENAI", "XAI"]


def test_entries_from_raw_is_case_insensitive_on_provider_name():
    raw = [{"provider": "openai", "model": "gpt-x", "enabled": True, "priority": 1}]
    entries = _entries_from_raw(_settings(), raw)
    assert entries[0].provider == "OPENAI"


def test_entries_from_raw_skips_non_dict_rows_defensively():
    entries = _entries_from_raw(_settings(), ["not-a-dict", *_CHAIN])
    assert [e.provider for e in entries] == ["OPENAI", "XAI"]


def test_entries_from_raw_resolves_empty_key_when_provider_not_locally_configured():
    entries = _entries_from_raw(_settings(gmb_xai_api_key=""), _CHAIN)
    assert entries[1].provider == "XAI"
    assert entries[1].api_key == ""


# ----------------------------------------------------------------------
# RemoteProviderConfigCache — hit / expiry / stale-serve / fail-closed
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_get_raw_chain_fetches_on_cold_cache():
    client = _FakeClient(_CHAIN)
    cache = _cache(client, ttl_seconds=60.0)
    result = await cache.get_raw_chain()
    assert result == _CHAIN
    assert client.call_count == 1


@pytest.mark.asyncio
async def test_get_raw_chain_serves_cached_copy_within_ttl():
    client = _FakeClient(_CHAIN, [{"provider": "GEMINI", "model": "g", "enabled": True, "priority": 1}])
    cache = _cache(client, ttl_seconds=60.0)
    first = await cache.get_raw_chain()
    second = await cache.get_raw_chain()
    assert first == second == _CHAIN
    assert client.call_count == 1


@pytest.mark.asyncio
async def test_get_raw_chain_refetches_after_ttl_expiry(monkeypatch):
    import app.services.ai.remote_provider_config as mod

    fake_time = {"t": 1000.0}
    monkeypatch.setattr(mod.time, "monotonic", lambda: fake_time["t"])

    second_chain = [{"provider": "GEMINI", "model": "g", "enabled": True, "priority": 1}]
    client = _FakeClient(_CHAIN, second_chain)
    cache = _cache(client, ttl_seconds=10.0)

    first = await cache.get_raw_chain()
    fake_time["t"] += 11.0
    second = await cache.get_raw_chain()

    assert first == _CHAIN
    assert second == second_chain
    assert client.call_count == 2


@pytest.mark.asyncio
async def test_get_raw_chain_serves_stale_copy_on_fetch_failure(monkeypatch):
    import app.services.ai.remote_provider_config as mod

    fake_time = {"t": 1000.0}
    monkeypatch.setattr(mod.time, "monotonic", lambda: fake_time["t"])

    client = _FakeClient(_CHAIN, None)
    cache = _cache(client, ttl_seconds=10.0)

    first = await cache.get_raw_chain()
    fake_time["t"] += 11.0
    second = await cache.get_raw_chain()

    assert first == second == _CHAIN
    assert client.call_count == 2


@pytest.mark.asyncio
async def test_get_raw_chain_raises_when_never_fetched_successfully():
    client = _FakeClient(None)
    cache = _cache(client, ttl_seconds=60.0)
    with pytest.raises(ExternalServiceException):
        await cache.get_raw_chain()


@pytest.mark.asyncio
async def test_get_entries_maps_current_raw_chain_through_settings():
    client = _FakeClient(_CHAIN)
    cache = _cache(client, ttl_seconds=60.0)
    entries = await cache.get_entries(_settings())
    assert [e.provider for e in entries] == ["OPENAI", "XAI"]


# ----------------------------------------------------------------------
# has_any_cached_chain / peek_usable — zero-network-call health checks
# ----------------------------------------------------------------------
def test_peek_usable_false_on_cold_cache():
    cache = _cache(_FakeClient(), ttl_seconds=60.0)
    assert cache.has_any_cached_chain() is False
    assert cache.peek_usable(_settings()) is False


@pytest.mark.asyncio
async def test_peek_usable_true_after_successful_fetch_with_a_locally_keyed_provider():
    client = _FakeClient(_CHAIN)
    cache = _cache(client, ttl_seconds=60.0)
    await cache.get_raw_chain()
    assert cache.has_any_cached_chain() is True
    assert cache.peek_usable(_settings()) is True


@pytest.mark.asyncio
async def test_peek_usable_false_when_cached_chain_has_no_locally_keyed_provider():
    client = _FakeClient(_CHAIN)
    cache = _cache(client, ttl_seconds=60.0)
    await cache.get_raw_chain()
    no_keys = _settings(gmb_openai_api_key="", gmb_gemini_api_key="", gmb_xai_api_key="")
    assert cache.peek_usable(no_keys) is False


@pytest.mark.asyncio
async def test_peek_usable_makes_no_network_call():
    client = _FakeClient(_CHAIN)
    cache = _cache(client, ttl_seconds=60.0)
    await cache.get_raw_chain()
    assert client.call_count == 1
    cache.peek_usable(_settings())
    cache.peek_usable(_settings())
    assert client.call_count == 1


@pytest.mark.asyncio
async def test_peek_usable_false_when_all_cached_entries_disabled():
    disabled_chain = [{"provider": "OPENAI", "model": "gpt-x", "enabled": False, "priority": 1}]
    client = _FakeClient(disabled_chain)
    cache = _cache(client, ttl_seconds=60.0)
    await cache.get_raw_chain()
    assert cache.peek_usable(_settings()) is False


# ----------------------------------------------------------------------
# FIX-A: bounded stale lifetime — TTL 60s / max-stale 300s zones
#
#   age <=  60s : fresh, zero network call
#   60s < age <= 300s : stale-but-allowed, refresh attempted, cached
#                        value served on failure
#   age  >  300s : too stale, cached value refused on failure
# ----------------------------------------------------------------------
def _patched_clock(monkeypatch):
    import app.services.ai.remote_provider_config as mod

    fake_time = {"t": 1000.0}
    monkeypatch.setattr(mod.time, "monotonic", lambda: fake_time["t"])
    return fake_time


@pytest.mark.asyncio
async def test_failed_refresh_within_max_stale_serves_cached_config(monkeypatch):
    fake_time = _patched_clock(monkeypatch)
    client = _FakeClient(_CHAIN, None)
    cache = _cache(client, ttl_seconds=60.0, max_stale_seconds=300.0)

    first = await cache.get_raw_chain()
    fake_time["t"] += 200.0  # age = 200s: past TTL, well within max-stale
    second = await cache.get_raw_chain()

    assert first == second == _CHAIN
    assert client.call_count == 2


@pytest.mark.asyncio
async def test_cached_config_remains_available_throughout_bounded_stale_period(monkeypatch):
    """Repeated failures across the ENTIRE stale-but-allowed window
    (60s < age <= 300s) must keep serving the same last-known-good value
    at every checkpoint, not just once."""
    fake_time = _patched_clock(monkeypatch)
    client = _FakeClient(_CHAIN, None, None, None, None, None)
    cache = _cache(client, ttl_seconds=60.0, max_stale_seconds=300.0)

    baseline = await cache.get_raw_chain()
    for elapsed in (70.0, 120.0, 180.0, 240.0, 299.0):
        fake_time["t"] = 1000.0 + elapsed
        result = await cache.get_raw_chain()
        assert result == baseline, f"expected cached value still served at age={elapsed}s"


@pytest.mark.asyncio
async def test_cached_config_is_rejected_once_max_stale_is_exceeded(monkeypatch):
    fake_time = _patched_clock(monkeypatch)
    client = _FakeClient(_CHAIN, None)
    cache = _cache(client, ttl_seconds=60.0, max_stale_seconds=300.0)

    await cache.get_raw_chain()
    fake_time["t"] += 301.0  # age = 301s: just past the bound
    with pytest.raises(ExternalServiceException):
        await cache.get_raw_chain()


@pytest.mark.asyncio
async def test_cached_config_stays_rejected_for_every_call_beyond_max_stale(monkeypatch):
    fake_time = _patched_clock(monkeypatch)
    client = _FakeClient(_CHAIN, None, None, None)
    cache = _cache(client, ttl_seconds=60.0, max_stale_seconds=300.0)

    await cache.get_raw_chain()
    for elapsed in (301.0, 1000.0, 100_000.0):
        fake_time["t"] = 1000.0 + elapsed
        with pytest.raises(ExternalServiceException):
            await cache.get_raw_chain()


@pytest.mark.asyncio
async def test_a_late_recovering_fetch_still_replaces_a_too_stale_cache(monkeypatch):
    """Even once a cached value is too stale to SERVE on failure, a
    refresh is still ATTEMPTED on every call — if Review Service recovers
    right at that call, the fresh value replaces the stale one instead of
    raising."""
    fake_time = _patched_clock(monkeypatch)
    second_chain = [{"provider": "GEMINI", "model": "g", "enabled": True, "priority": 1}]
    client = _FakeClient(_CHAIN, second_chain)
    cache = _cache(client, ttl_seconds=60.0, max_stale_seconds=300.0)

    await cache.get_raw_chain()
    fake_time["t"] += 301.0
    recovered = await cache.get_raw_chain()

    assert recovered == second_chain
    assert client.call_count == 2


@pytest.mark.asyncio
async def test_failed_fetch_never_advances_cached_at(monkeypatch):
    fake_time = _patched_clock(monkeypatch)
    client = _FakeClient(_CHAIN, None, None)
    cache = _cache(client, ttl_seconds=60.0, max_stale_seconds=300.0)

    await cache.get_raw_chain()
    cached_at_after_success = cache._cached_at

    fake_time["t"] += 100.0
    await cache.get_raw_chain()
    fake_time["t"] += 100.0
    await cache.get_raw_chain()

    assert cache._cached_at == cached_at_after_success


@pytest.mark.asyncio
async def test_never_fetched_and_failing_raises_regardless_of_max_stale():
    """The never-successfully-fetched case is unaffected by FIX-A — it
    already raised before this fix and must continue to."""
    client = _FakeClient(None)
    cache = _cache(client, ttl_seconds=60.0, max_stale_seconds=300.0)
    with pytest.raises(ExternalServiceException):
        await cache.get_raw_chain()


@pytest.mark.asyncio
async def test_peek_usable_false_once_cached_config_exceeds_max_stale(monkeypatch):
    fake_time = _patched_clock(monkeypatch)
    client = _FakeClient(_CHAIN)
    cache = _cache(client, ttl_seconds=60.0, max_stale_seconds=300.0)

    await cache.get_raw_chain()
    assert cache.peek_usable(_settings()) is True

    fake_time["t"] += 301.0
    assert cache.peek_usable(_settings()) is False


@pytest.mark.asyncio
async def test_peek_usable_true_throughout_stale_but_allowed_window(monkeypatch):
    fake_time = _patched_clock(monkeypatch)
    client = _FakeClient(_CHAIN)
    cache = _cache(client, ttl_seconds=60.0, max_stale_seconds=300.0)

    await cache.get_raw_chain()
    fake_time["t"] += 200.0  # past TTL, within max-stale
    assert cache.peek_usable(_settings()) is True


@pytest.mark.asyncio
async def test_has_any_cached_chain_stays_true_past_max_stale_unlike_peek_usable(monkeypatch):
    """`has_any_cached_chain` only answers "has a fetch ever succeeded" —
    unlike `peek_usable`, it is not itself a usability claim, so FIX-A's
    bound does not change its semantics: it stays `True` even once the
    cached value is too stale for `peek_usable`/`get_raw_chain` to treat
    as usable."""
    fake_time = _patched_clock(monkeypatch)
    client = _FakeClient(_CHAIN)
    cache = _cache(client, ttl_seconds=60.0, max_stale_seconds=300.0)

    await cache.get_raw_chain()
    fake_time["t"] += 301.0

    assert cache.has_any_cached_chain() is True
    assert cache.peek_usable(_settings()) is False


@pytest.mark.asyncio
async def test_shared_reply_and_post_bridges_use_the_identical_cache_singleton():
    """AI-COMMON-5 Step 10 / FIX-A regression guard: reply and post must
    keep resolving to the exact same `RemoteProviderConfigCache` instance
    — not just equal-by-value, but `is`-identical, so a fetch triggered by
    one consumer immediately benefits the other and the bounded-stale
    clock is shared, not duplicated."""
    import app.services.ai.post_provider_config as post_mod
    import app.services.ai.provider_config as reply_mod
    from app.services.ai.remote_provider_config import shared_provider_config_cache

    assert reply_mod.shared_provider_config_cache is shared_provider_config_cache
    assert post_mod.shared_provider_config_cache is shared_provider_config_cache
    assert reply_mod.shared_provider_config_cache is post_mod.shared_provider_config_cache
