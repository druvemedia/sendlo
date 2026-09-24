"""GMB-10D.3: GMB consumes Super Admin's CENTRAL image-provider configuration.

Covers the additive `ReviewServiceClient.get_effective_image_providers`, the
second (image) instance of `RemoteProviderConfigCache`, and
`image_generators.get_image_generator` building its router from the central
provider/model rows + local credentials only. No real network: `respx` for the
client, fakes for the cache fetch and the provider adapters.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
import respx

from app.clients.review_service_client import ReviewServiceClient
from app.core.config import Settings, get_settings
from app.services.ai import remote_provider_config as rpc
from app.services.ai.remote_provider_config import (
    RemoteProviderConfigCache,
    _entries_from_raw,
    _image_entries_from_raw,
    shared_image_provider_config_cache,
    shared_provider_config_cache,
)
from app.services.image import image_generators as ig
from app.services.image.image_generators import ImageGeneratorUnavailable, get_image_generator
from sendlo_ai import AIErrorKind, ImageAdapter, ImageResult, ProviderError
from sendlo_shared.exceptions import ExternalServiceException
from tests.image_test_utils import make_image

OPENAI_A, OPENAI_B = "gpt-image-2.5-sunburst", "gpt-image-2.5-flare"
GEMINI_A, GEMINI_C = "gemini-3.1-flash-image", "gemini-3-pro-image"
_BASE = "http://review-service:8000"
_IMAGE_URL = f"{_BASE}/api/v1/internal/review/ai/image-providers/effective"
_TEXT_URL = f"{_BASE}/api/v1/internal/review/ai/providers/effective"


def _row(provider, model, priority, enabled=True):
    return {"provider": provider, "model": model, "enabled": enabled, "priority": priority}


def _settings(**over) -> Settings:
    base = {
        "review_service_url": _BASE, "admin_service_credential": "test-shared-credential",
        "review_service_call_timeout_seconds": 5.0, "gmb_openai_api_key": "openai-local-key",
        "gmb_gemini_api_key": "gemini-local-key", "gmb_xai_api_key": "xai-local-key",
        "gmb_post_image_mode": "remote",
    }
    return get_settings().model_copy(update={**base, **over})


# ======================================================================
# client
# ======================================================================
@respx.mock
@pytest.mark.asyncio
async def test_client_fetches_the_image_chain_from_its_own_endpoint_with_the_shared_credential():
    route = respx.get(_IMAGE_URL).mock(return_value=httpx.Response(200, json={"data": {"providers": [_row("OPENAI", OPENAI_B, 1)]}}))
    text_route = respx.get(_TEXT_URL).mock(return_value=httpx.Response(200, json={"data": {"providers": []}}))
    client = ReviewServiceClient(settings=_settings())

    assert await client.get_effective_image_providers() == [_row("OPENAI", OPENAI_B, 1)]

    assert route.calls.last.request.headers["Authorization"] == "Bearer test-shared-credential"
    assert text_route.call_count == 0  # never touches the text endpoint


@respx.mock
@pytest.mark.asyncio
async def test_text_client_method_is_unchanged_and_does_not_touch_the_image_endpoint():
    text_route = respx.get(_TEXT_URL).mock(return_value=httpx.Response(200, json={"data": {"providers": [_row("XAI", "grok", 1)]}}))
    image_route = respx.get(_IMAGE_URL).mock(return_value=httpx.Response(200, json={"data": {"providers": []}}))
    client = ReviewServiceClient(settings=_settings())

    assert await client.get_effective_providers() == [_row("XAI", "grok", 1)]
    assert image_route.call_count == 0 and text_route.call_count == 1


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 404, 429, 500, 502])
async def test_client_returns_none_for_any_non_200(status):
    respx.get(_IMAGE_URL).mock(return_value=httpx.Response(status, json={"error": "x"}))
    assert await ReviewServiceClient(settings=_settings()).get_effective_image_providers() is None


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, content=b"not json"),
        httpx.Response(200, json={}),
        httpx.Response(200, json={"data": None}),
        httpx.Response(200, json={"data": {}}),
        httpx.Response(200, json={"data": {"providers": "OPENAI"}}),
        httpx.Response(200, json={"data": {"providers": {"provider": "OPENAI"}}}),
        httpx.Response(200, json=["x"]),
    ],
)
async def test_client_returns_none_for_a_malformed_body_and_never_raises(response):
    respx.get(_IMAGE_URL).mock(return_value=response)
    assert await ReviewServiceClient(settings=_settings()).get_effective_image_providers() is None


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), httpx.ConnectTimeout("t")])
async def test_client_returns_none_on_network_failure_and_never_raises(exc):
    respx.get(_IMAGE_URL).mock(side_effect=exc)
    assert await ReviewServiceClient(settings=_settings()).get_effective_image_providers() is None


@respx.mock
@pytest.mark.asyncio
async def test_client_passes_through_an_empty_chain_distinct_from_failure():
    respx.get(_IMAGE_URL).mock(return_value=httpx.Response(200, json={"data": {"providers": []}}))
    assert await ReviewServiceClient(settings=_settings()).get_effective_image_providers() == []


# ======================================================================
# entries mapping (config vs credentials, defensive filters)
# ======================================================================
def test_image_entries_take_provider_and_model_from_central_rows_and_keys_only_from_local_settings():
    entries = _image_entries_from_raw(
        _settings(), [_row("OPENAI", OPENAI_B, 1), _row("GEMINI", GEMINI_C, 2)])
    assert [(e.provider, e.model, e.priority, e.api_key) for e in entries] == [
        ("OPENAI", OPENAI_B, 1, "openai-local-key"), ("GEMINI", GEMINI_C, 2, "gemini-local-key")]


def test_a_credential_smuggled_into_a_central_row_is_never_read():
    row = {**_row("OPENAI", OPENAI_B, 1), "api_key": "sk-from-review-service"}
    (entry,) = _image_entries_from_raw(_settings(), [row])
    assert entry.api_key == "openai-local-key"


@pytest.mark.parametrize(
    "raw",
    [
        _row("XAI", "grok-2-image", 1),  # text-only provider
        _row("OPENAI", "gpt-4o", 1),  # text model
        _row("OPENAI", "gpt-image-1", 1),  # legacy / not in catalog
        _row("OPENAI", GEMINI_A, 1),  # another provider's model
        _row("GEMINI", "gemini-3.1-flash-image/../../x", 1),  # path-ish
        _row("GEMINI", "", 1),
        {"provider": "OPENAI", "model": None, "enabled": True, "priority": 1},
        {"provider": "OPENAI", "model": OPENAI_B, "enabled": "true", "priority": 1},  # not a bool
        {"provider": "OPENAI", "model": OPENAI_B, "enabled": True, "priority": True},  # bool as int
        {"provider": "OPENAI", "model": OPENAI_B, "enabled": True, "priority": "1"},
        "not-a-dict", None, 5,
    ],
)
def test_unsafe_or_malformed_rows_are_dropped_before_any_adapter_is_involved(raw):
    assert _image_entries_from_raw(_settings(), [raw]) == []


def test_one_bad_row_never_discards_the_good_ones():
    entries = _image_entries_from_raw(_settings(), [_row("XAI", "g", 0), _row("OPENAI", OPENAI_A, 1), "junk"])
    assert [e.provider for e in entries] == [ "OPENAI"]


def test_text_entry_mapping_is_unchanged_it_still_accepts_xai_and_any_text_model():
    text = _entries_from_raw(_settings(), [_row("XAI", "grok-3", 0), _row("OPENAI", "gpt-4o-mini", 1)])
    assert [(e.provider, e.model) for e in text] == [("XAI", "grok-3"), ("OPENAI", "gpt-4o-mini")]


# ======================================================================
# cache: same behaviour as the text cache, as an independent instance
# ======================================================================
class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class _Fetch:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = 0

    async def __call__(self):
        self.calls += 1
        item = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        return item


def _cache(fetch, monkeypatch, *, ttl=60.0, max_stale=300.0, cooldown=5.0):
    clock = _Clock()
    monkeypatch.setattr(rpc.time, "monotonic", clock)
    cache = RemoteProviderConfigCache(
        fetch=fetch, entries_builder=_image_entries_from_raw,
        ttl_seconds=ttl, max_stale_seconds=max_stale, failure_cooldown_seconds=cooldown,
    )
    return cache, clock


_CHAIN = [_row("OPENAI", OPENAI_A, 1)]


@pytest.mark.asyncio
async def test_singleton_image_cache_is_a_separate_instance_with_the_same_policy_settings():
    s = get_settings()
    assert shared_image_provider_config_cache is not shared_provider_config_cache
    assert shared_image_provider_config_cache._entries_builder is _image_entries_from_raw
    assert shared_provider_config_cache._entries_builder is _entries_from_raw
    for attr, value in (("_ttl", s.review_service_config_cache_ttl_seconds),
                        ("_max_stale", s.review_service_config_max_stale_seconds),
                        ("_failure_cooldown", s.review_service_config_refresh_failure_cooldown_seconds)):
        assert getattr(shared_image_provider_config_cache, attr) == value
    assert (s.review_service_config_cache_ttl_seconds, s.review_service_config_max_stale_seconds,
            s.review_service_config_refresh_failure_cooldown_seconds) == (60.0, 300.0, 5.0)  # documented defaults
    assert s.review_service_call_timeout_seconds == 10.0


@pytest.mark.asyncio
async def test_config_is_served_from_cache_within_the_ttl_then_refreshed_after_it(monkeypatch):
    fetch = _Fetch(_CHAIN, [_row("GEMINI", GEMINI_C, 1)])
    cache, clock = _cache(fetch, monkeypatch)

    first = await cache.get_entries(_settings())
    clock.now += 59
    again = await cache.get_entries(_settings())
    assert fetch.calls == 1 and [e.provider for e in first] == [e.provider for e in again] == ["OPENAI"]

    clock.now += 2  # past the 60 s TTL: an admin change is now picked up, no restart
    changed = await cache.get_entries(_settings())
    assert fetch.calls == 2 and [(e.provider, e.model) for e in changed] == [("GEMINI", GEMINI_C)]


@pytest.mark.asyncio
async def test_last_good_config_is_served_during_an_outage_up_to_the_stale_maximum(monkeypatch):
    fetch = _Fetch(_CHAIN, None)
    cache, clock = _cache(fetch, monkeypatch)
    await cache.get_entries(_settings())

    clock.now += 120  # expired, refresh fails, still within the 300 s bound
    entries = await cache.get_entries(_settings())
    assert [e.model for e in entries] == [OPENAI_A]

    clock.now += 200  # 320 s since the last good fetch: no longer trusted
    with pytest.raises(ExternalServiceException):
        await cache.get_entries(_settings())


@pytest.mark.asyncio
async def test_never_fetched_and_unreachable_fails_closed_never_with_a_default_chain(monkeypatch):
    cache, _ = _cache(_Fetch(None), monkeypatch)
    with pytest.raises(ExternalServiceException):
        await cache.get_entries(_settings())


@pytest.mark.asyncio
async def test_failure_cooldown_suppresses_repeated_refresh_attempts(monkeypatch):
    fetch = _Fetch(_CHAIN, None)
    cache, clock = _cache(fetch, monkeypatch, cooldown=5.0)
    await cache.get_entries(_settings())
    clock.now += 61
    await cache.get_entries(_settings())  # real failed attempt -> stale served, cooldown starts
    calls_after_failure = fetch.calls
    clock.now += 2
    await cache.get_entries(_settings())  # inside the 5 s cooldown: no new fetch
    assert fetch.calls == calls_after_failure
    clock.now += 4  # cooldown over
    await cache.get_entries(_settings())
    assert fetch.calls == calls_after_failure + 1


@pytest.mark.asyncio
async def test_concurrent_callers_share_one_refresh(monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def slow_fetch():
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return _CHAIN

    cache, _ = _cache(slow_fetch, monkeypatch)
    tasks = [asyncio.create_task(cache.get_entries(_settings())) for _ in range(8)]
    await asyncio.wait_for(started.wait(), 1)
    release.set()
    results = await asyncio.gather(*tasks)

    assert calls == 1 and all([e.model for e in r] == [OPENAI_A] for r in results)


@pytest.mark.asyncio
async def test_an_empty_central_chain_is_valid_and_distinct_from_a_failure(monkeypatch):
    cache, _ = _cache(_Fetch([]), monkeypatch)
    assert await cache.get_entries(_settings()) == []


@pytest.mark.asyncio
async def test_image_and_text_caches_fail_independently(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(rpc.time, "monotonic", clock)
    image = RemoteProviderConfigCache(fetch=_Fetch(None), entries_builder=_image_entries_from_raw,
                                      ttl_seconds=60, max_stale_seconds=300, failure_cooldown_seconds=5)
    text = RemoteProviderConfigCache(fetch=_Fetch([_row("OPENAI", "gpt-4o-mini", 0)]),
                                     ttl_seconds=60, max_stale_seconds=300, failure_cooldown_seconds=5)
    with pytest.raises(ExternalServiceException):  # the image config outage ...
        await image.get_entries(_settings())
    assert [e.model for e in await text.get_entries(_settings())] == ["gpt-4o-mini"]  # ... never breaks text


def test_a_cache_needs_a_fetch_source_and_text_default_is_backward_compatible():
    with pytest.raises(ValueError):
        RemoteProviderConfigCache(ttl_seconds=1, max_stale_seconds=1, failure_cooldown_seconds=1)

    class _Client:
        async def get_effective_providers(self):
            return [_row("OPENAI", "gpt-4o-mini", 0)]

    legacy = RemoteProviderConfigCache(client=_Client(), ttl_seconds=1, max_stale_seconds=1, failure_cooldown_seconds=1)
    assert asyncio.run(legacy.get_raw_chain()) == [_row("OPENAI", "gpt-4o-mini", 0)]


# ======================================================================
# generator wiring: central provider + model, local credentials
# ======================================================================
class _RecAdapter(ImageAdapter):
    def __init__(self, name, log, *, exc=None):
        self.name = name
        self._log, self._exc = log, exc

    async def generate(self, *, model, prompt, aspect, timeout_seconds):
        self._log.append(("generate", self.name, model))
        if self._exc:
            raise self._exc
        return ImageResult(data=make_image(), mime_type="image/jpeg", model=model, request_id=None)


@pytest.fixture
def central(monkeypatch):
    """Stub the image cache's raw chain and record which adapters get built
    (a real `ImageRouter` runs over recording fakes: no SDK, no network)."""
    state = {"raw": [], "built": [], "log": [], "exc": {}}

    async def raw_chain():
        if state["raw"] is None:
            raise ExternalServiceException("AI provider configuration is currently unavailable")
        return state["raw"]

    monkeypatch.setattr(shared_image_provider_config_cache, "get_raw_chain", raw_chain)

    real_build = ig.build_image_router

    def build(entries, **kw):
        def factory(provider, key):
            state["built"].append((provider, key))
            return _RecAdapter(provider, state["log"], exc=state["exc"].get(provider))

        return real_build(entries, adapter_factory=factory, **kw)

    monkeypatch.setattr(ig, "build_image_router", build)
    return state


@pytest.mark.asyncio
async def test_generation_uses_the_centrally_configured_model_for_each_provider(central):
    central["raw"] = [_row("OPENAI", OPENAI_B, 1), _row("GEMINI", GEMINI_C, 2)]
    gen = await get_image_generator(_settings())

    out = await gen.generate("prompt")

    assert central["log"] == [("generate", "OPENAI", OPENAI_B)]
    assert (out.provider, out.model) == ("OPENAI", OPENAI_B)
    assert central["built"] == [("OPENAI", "openai-local-key"), ("GEMINI", "gemini-local-key")]  # keys are local


@pytest.mark.asyncio
async def test_changing_the_central_model_takes_effect_on_the_next_generation_with_no_restart(central):
    central["raw"] = [_row("OPENAI", OPENAI_A, 1)]
    await (await get_image_generator(_settings())).generate("p")
    central["raw"] = [_row("OPENAI", OPENAI_B, 1)]  # Super Admin switches the model
    await (await get_image_generator(_settings())).generate("p")
    central["raw"] = [_row("GEMINI", GEMINI_C, 1)]  # ... and then the provider
    await (await get_image_generator(_settings())).generate("p")
    assert [(p, m) for _, p, m in central["log"]] == [("OPENAI", OPENAI_A), ("OPENAI", OPENAI_B), ("GEMINI", GEMINI_C)]


@pytest.mark.asyncio
async def test_priority_decides_the_order_and_a_transient_failure_falls_back_to_the_next_provider(central):
    central["raw"] = [_row("GEMINI", GEMINI_A, 5), _row("OPENAI", OPENAI_A, 2)]  # OPENAI has the lower priority number
    central["exc"]["OPENAI"] = ProviderError(AIErrorKind.RATE_LIMITED)
    out = await (await get_image_generator(_settings())).generate("p")

    assert central["log"] == [("generate", "OPENAI", OPENAI_A), ("generate", "GEMINI", GEMINI_A)]
    assert (out.provider, out.model) == ("GEMINI", GEMINI_A)


@pytest.mark.asyncio
async def test_safety_refusal_stops_the_chain(central):
    central["raw"] = [_row("OPENAI", OPENAI_A, 1), _row("GEMINI", GEMINI_A, 2)]
    central["exc"]["OPENAI"] = ProviderError(AIErrorKind.SAFETY_REFUSAL)
    with pytest.raises(ProviderError):
        await (await get_image_generator(_settings())).generate("p")
    assert [p for _, p, _ in central["log"]] == ["OPENAI"]


@pytest.mark.asyncio
async def test_a_provider_with_no_local_credential_is_skipped_with_zero_network_activity(central):
    central["raw"] = [_row("OPENAI", OPENAI_A, 1), _row("GEMINI", GEMINI_A, 2)]
    gen = await get_image_generator(_settings(gmb_openai_api_key=""))  # centrally enabled, no local key

    await gen.generate("p")

    assert central["built"] == [("GEMINI", "gemini-local-key")]  # OPENAI's adapter was never even constructed
    assert central["log"] == [("generate", "GEMINI", GEMINI_A)]


@pytest.mark.asyncio
async def test_no_local_credential_for_anything_becomes_no_provider_before_any_router_is_built(central):
    central["raw"] = [_row("OPENAI", OPENAI_A, 1), _row("GEMINI", GEMINI_A, 2)]
    with pytest.raises(ImageGeneratorUnavailable) as e:
        await get_image_generator(_settings(gmb_openai_api_key="", gmb_gemini_api_key="  "))
    assert e.value.reason == "NO_PROVIDER" and central["built"] == [] and central["log"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [[], [_row("OPENAI", OPENAI_A, 1, enabled=False)], [_row("XAI", "grok-2-image", 1)],
     [_row("OPENAI", "gpt-image-1", 1)], [_row("OPENAI", "gpt-4o", 1)]],
)
async def test_empty_disabled_or_unsupported_central_config_is_no_provider(central, raw):
    central["raw"] = raw
    with pytest.raises(ImageGeneratorUnavailable) as e:
        await get_image_generator(_settings())
    assert e.value.reason == "NO_PROVIDER" and central["built"] == []


@pytest.mark.asyncio
async def test_config_unavailable_is_reported_as_such(central):
    central["raw"] = None
    with pytest.raises(ImageGeneratorUnavailable) as e:
        await get_image_generator(_settings())
    assert e.value.reason == "CONFIG_UNAVAILABLE"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,reason", [("off", "DISABLED"), ("", "DISABLED"), ("bogus", "DISABLED")])
async def test_the_deployment_switch_is_respected_without_touching_central_config(central, mode, reason):
    central["raw"] = [_row("OPENAI", OPENAI_A, 1)]
    with pytest.raises(ImageGeneratorUnavailable) as e:
        await get_image_generator(_settings(gmb_post_image_mode=mode))
    assert e.value.reason == reason and central["built"] == []


@pytest.mark.asyncio
async def test_template_mode_needs_no_central_config(central):
    central["raw"] = None  # even an outage does not matter for the offline stand-in
    out = await (await get_image_generator(_settings(gmb_post_image_mode="template"))).generate("p")
    assert out.provider == "template"


# ======================================================================
# the old local image-model settings are gone and inert
# ======================================================================
def test_local_image_model_settings_no_longer_exist_and_env_values_are_ignored(monkeypatch):
    monkeypatch.setenv("GMB_POST_IMAGE_OPENAI_MODEL", "gpt-image-1")
    monkeypatch.setenv("GMB_POST_IMAGE_GEMINI_MODEL", "gemini-2.5-flash-image")
    s = Settings()
    assert not hasattr(s, "gmb_post_image_openai_model") and not hasattr(s, "gmb_post_image_gemini_model")
    assert "GMB_POST_IMAGE_OPENAI_MODEL" not in {f.alias for f in Settings.model_fields.values() if f.alias}
    assert not hasattr(ig, "image_models")  # the env-model helper was removed too


@pytest.mark.asyncio
async def test_env_model_values_cannot_influence_the_model_used(central, monkeypatch):
    monkeypatch.setenv("GMB_POST_IMAGE_OPENAI_MODEL", "gpt-image-1")
    central["raw"] = [_row("OPENAI", OPENAI_B, 1)]
    await (await get_image_generator(_settings())).generate("p")
    assert central["log"] == [("generate", "OPENAI", OPENAI_B)]


def test_the_deployment_flag_and_local_keys_are_still_local_settings():
    fields = {f.alias for f in Settings.model_fields.values() if f.alias}
    assert {"GMB_POST_IMAGE_MODE", "GMB_OPENAI_API_KEY", "GMB_GEMINI_API_KEY"} <= fields
