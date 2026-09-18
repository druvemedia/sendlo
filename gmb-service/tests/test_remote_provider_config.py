"""AI-COMMON-5 / FIX-A / AI-COMMON-6: `RemoteProviderConfigCache` and
`_entries_from_raw` — the shared, process-local TTL cache both GMB
Review-Reply AI and GMB Post AI consume. Pure unit tests against a fake
`ReviewServiceClient` (no real HTTP, no DB) — verifies cache hit/expiry,
bounded stale-serve-on-failure, fail-closed-when-never-fetched,
fail-closed-once-too-stale, the config-vs-credential mapping, strict
per-row response validation, and (AI-COMMON-6) single-flight refresh
coordination plus the failure cooldown.

FIX-A note: unless a test is specifically about the bounded-stale
boundary, `_cache()` below defaults `max_stale_seconds` to a value far
larger than any TTL used in this file, so those tests exercise the same
"serve stale forever within policy" path as before FIX-A without needing
to know about the new bound.

AI-COMMON-6 note: `_cache()` also defaults `failure_cooldown_seconds` to
`0.0` — a cooldown that never actually suppresses anything (an elapsed
time is never `< 0.0`) — so every pre-existing test in this file keeps
observing "every call past TTL attempts a real fetch" exactly as before
this phase, unless a test explicitly opts into a nonzero cooldown to
exercise it.
"""

from __future__ import annotations

import asyncio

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


def _cache(
    client,
    *,
    ttl_seconds: float,
    max_stale_seconds: float = _LARGE_MAX_STALE,
    failure_cooldown_seconds: float = 0.0,
):
    return RemoteProviderConfigCache(
        client=client,
        ttl_seconds=ttl_seconds,
        max_stale_seconds=max_stale_seconds,
        failure_cooldown_seconds=failure_cooldown_seconds,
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


class _SlowFakeClient:
    """Like `_FakeClient`, but each call blocks on an `asyncio.Event`
    until the test releases it — used to prove single-flight behavior by
    holding a "network call in flight" state open while other callers
    pile up behind the lock."""

    def __init__(self, *responses):
        self._responses = list(responses)
        self.call_count = 0
        self.started = asyncio.Event()
        self._release = asyncio.Event()

    def release(self):
        self._release.set()

    async def get_effective_providers(self):
        self.call_count += 1
        idx = self.call_count - 1
        self.started.set()
        await self._release.wait()
        return self._responses[idx]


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


# ----------------------------------------------------------------------
# AI-COMMON-6: strict per-row response validation — a malformed row is
# dropped, never crashes the process, never partially trusts a bad field.
# ----------------------------------------------------------------------
def test_entries_from_raw_drops_row_with_non_string_provider():
    raw = [{"provider": 123, "model": "m", "enabled": True, "priority": 1}, *_CHAIN]
    entries = _entries_from_raw(_settings(), raw)
    assert [e.provider for e in entries] == ["OPENAI", "XAI"]


def test_entries_from_raw_drops_row_with_non_string_model():
    raw = [{"provider": "OPENAI", "model": 42, "enabled": True, "priority": 1}]
    entries = _entries_from_raw(_settings(), raw)
    assert entries == []


def test_entries_from_raw_drops_row_with_non_bool_enabled():
    """Also proves `enabled` is no longer loosely coerced with `bool()` —
    `bool("false")` is `True` in Python, which would have silently
    mis-enabled a provider Review Service meant to report as disabled."""
    raw = [{"provider": "OPENAI", "model": "m", "enabled": "false", "priority": 1}]
    entries = _entries_from_raw(_settings(), raw)
    assert entries == []


def test_entries_from_raw_drops_row_with_non_int_priority():
    """The core AI-COMMON-6 fix: this used to raise an uncaught
    `ValueError` from `int("not-a-number")` instead of following the
    controlled config-unavailable path — now it is simply dropped, like
    any other malformed row."""
    raw = [{"provider": "OPENAI", "model": "m", "enabled": True, "priority": "not-a-number"}]
    entries = _entries_from_raw(_settings(), raw)
    assert entries == []


def test_entries_from_raw_drops_row_with_bool_priority():
    """`bool` is an `int` subclass in Python — `isinstance(True, int)` is
    `True` — so a `priority: true` row must be excluded explicitly, not
    accidentally accepted as `priority=1`."""
    raw = [{"provider": "OPENAI", "model": "m", "enabled": True, "priority": True}]
    entries = _entries_from_raw(_settings(), raw)
    assert entries == []


def test_entries_from_raw_drops_row_missing_a_required_field():
    raw = [{"provider": "OPENAI", "model": "m", "enabled": True}]  # no priority
    entries = _entries_from_raw(_settings(), raw)
    assert entries == []


def test_entries_from_raw_one_malformed_row_does_not_affect_other_valid_rows():
    raw = [
        {"provider": "OPENAI", "model": "m", "enabled": True, "priority": "bad"},
        *_CHAIN,
    ]
    entries = _entries_from_raw(_settings(), raw)
    assert [e.provider for e in entries] == ["OPENAI", "XAI"]


@pytest.mark.asyncio
async def test_get_entries_never_raises_on_a_malformed_cached_chain():
    """End-to-end: a malformed row reaching `get_entries` (e.g. Review
    Service starts returning a subtly wrong shape) must not crash the
    caller — it should just resolve to whatever valid entries remain."""
    malformed = [{"provider": "OPENAI", "model": "m", "enabled": True, "priority": "bad"}]
    client = _FakeClient(malformed)
    cache = _cache(client, ttl_seconds=60.0)
    entries = await cache.get_entries(_settings())
    assert entries == []


# ----------------------------------------------------------------------
# AI-COMMON-6: single-flight refresh coordination
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_two_concurrent_expired_cache_callers_produce_one_fetch():
    slow_client = _SlowFakeClient(_CHAIN)
    cache = _cache(slow_client, ttl_seconds=60.0)

    task_a = asyncio.create_task(cache.get_raw_chain())
    task_b = asyncio.create_task(cache.get_raw_chain())

    await asyncio.wait_for(slow_client.started.wait(), timeout=1.0)
    await asyncio.sleep(0)  # let the second caller reach (and block on) the lock
    slow_client.release()

    result_a, result_b = await asyncio.gather(task_a, task_b)
    assert result_a == result_b == _CHAIN
    assert slow_client.call_count == 1


@pytest.mark.asyncio
async def test_many_concurrent_callers_produce_one_refresh():
    slow_client = _SlowFakeClient(_CHAIN)
    cache = _cache(slow_client, ttl_seconds=60.0)

    tasks = [asyncio.create_task(cache.get_raw_chain()) for _ in range(20)]
    await asyncio.wait_for(slow_client.started.wait(), timeout=1.0)
    await asyncio.sleep(0)
    slow_client.release()

    results = await asyncio.gather(*tasks)
    assert all(r == _CHAIN for r in results)
    assert slow_client.call_count == 1


@pytest.mark.asyncio
async def test_refresh_success_wakes_all_waiters_with_fresh_config():
    slow_client = _SlowFakeClient(_CHAIN)
    cache = _cache(slow_client, ttl_seconds=60.0)

    tasks = [asyncio.create_task(cache.get_raw_chain()) for _ in range(5)]
    await asyncio.wait_for(slow_client.started.wait(), timeout=1.0)
    await asyncio.sleep(0)
    slow_client.release()

    for result in await asyncio.gather(*tasks):
        assert result == _CHAIN


@pytest.mark.asyncio
async def test_refresh_failure_preserves_bounded_stale_behavior_under_concurrency(monkeypatch):
    fake_time = _patched_clock(monkeypatch)
    client = _FakeClient(_CHAIN, None, None, None)
    cache = _cache(client, ttl_seconds=60.0, max_stale_seconds=300.0, failure_cooldown_seconds=0.0)

    await cache.get_raw_chain()
    fake_time["t"] += 70.0  # past TTL, within max-stale

    results = await asyncio.gather(*(cache.get_raw_chain() for _ in range(3)))
    assert all(r == _CHAIN for r in results)


# ----------------------------------------------------------------------
# AI-COMMON-6: failure cooldown
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_failed_refresh_cooldown_suppresses_repeated_network_calls(monkeypatch):
    fake_time = _patched_clock(monkeypatch)
    client = _FakeClient(_CHAIN, None, None, None)
    cache = _cache(client, ttl_seconds=60.0, max_stale_seconds=300.0, failure_cooldown_seconds=5.0)

    await cache.get_raw_chain()
    fake_time["t"] += 70.0  # expire the cache
    first_failure = await cache.get_raw_chain()
    assert client.call_count == 2  # the real failed attempt

    fake_time["t"] += 1.0  # still well within the 5s cooldown
    second_call = await cache.get_raw_chain()
    fake_time["t"] += 1.0
    third_call = await cache.get_raw_chain()

    assert first_failure == second_call == third_call == _CHAIN
    assert client.call_count == 2  # no additional network calls during cooldown


@pytest.mark.asyncio
async def test_cooldown_expiry_allows_another_refresh(monkeypatch):
    fake_time = _patched_clock(monkeypatch)
    second_chain = [{"provider": "GEMINI", "model": "g", "enabled": True, "priority": 1}]
    client = _FakeClient(_CHAIN, None, second_chain)
    cache = _cache(client, ttl_seconds=60.0, max_stale_seconds=300.0, failure_cooldown_seconds=5.0)

    await cache.get_raw_chain()
    fake_time["t"] += 70.0
    await cache.get_raw_chain()  # fails, starts cooldown
    assert client.call_count == 2

    fake_time["t"] += 6.0  # past the 5s cooldown
    recovered = await cache.get_raw_chain()

    assert recovered == second_chain
    assert client.call_count == 3


@pytest.mark.asyncio
async def test_successful_refresh_clears_cooldown_immediately(monkeypatch):
    fake_time = _patched_clock(monkeypatch)
    second_chain = [{"provider": "GEMINI", "model": "g", "enabled": True, "priority": 1}]
    client = _FakeClient(_CHAIN, second_chain)
    cache = _cache(client, ttl_seconds=10.0, max_stale_seconds=300.0, failure_cooldown_seconds=5.0)

    await cache.get_raw_chain()
    assert cache._last_failure_at is None
    fake_time["t"] += 11.0
    await cache.get_raw_chain()
    assert cache._last_failure_at is None  # never entered cooldown at all


@pytest.mark.asyncio
async def test_cooldown_never_extends_max_stale_age(monkeypatch):
    """A run of failures during cooldown must not push `_cached_at`
    forward — the staleness clock is independent of the cooldown clock."""
    fake_time = _patched_clock(monkeypatch)
    client = _FakeClient(_CHAIN, None, None)
    cache = _cache(client, ttl_seconds=60.0, max_stale_seconds=300.0, failure_cooldown_seconds=5.0)

    await cache.get_raw_chain()
    cached_at_after_success = cache._cached_at

    fake_time["t"] += 70.0
    await cache.get_raw_chain()  # real failure
    fake_time["t"] += 1.0
    await cache.get_raw_chain()  # cooldown-skipped

    assert cache._cached_at == cached_at_after_success


@pytest.mark.asyncio
async def test_cached_config_rejected_after_max_stale_even_during_cooldown(monkeypatch):
    fake_time = _patched_clock(monkeypatch)
    client = _FakeClient(_CHAIN, None)
    cache = _cache(client, ttl_seconds=60.0, max_stale_seconds=300.0, failure_cooldown_seconds=5.0)

    await cache.get_raw_chain()
    fake_time["t"] += 301.0  # past max-stale
    with pytest.raises(ExternalServiceException):
        await cache.get_raw_chain()  # real failure, starts cooldown, still raises

    fake_time["t"] += 1.0  # within cooldown, still past max-stale
    with pytest.raises(ExternalServiceException):
        await cache.get_raw_chain()  # cooldown-skipped, still raises


@pytest.mark.asyncio
async def test_never_fetched_cache_fails_normally_regardless_of_cooldown(monkeypatch):
    _patched_clock(monkeypatch)
    client = _FakeClient(None)
    cache = _cache(client, ttl_seconds=60.0, max_stale_seconds=300.0, failure_cooldown_seconds=5.0)
    with pytest.raises(ExternalServiceException):
        await cache.get_raw_chain()
