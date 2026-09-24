"""AI-COMMON-5: GMB's shared provider-configuration bridge — replaces the
temporary, env-only, single-provider seams AI-COMMON-3/4 shipped
(`provider_config.py`'s/`post_provider_config.py`'s old `GMB_REPLY_AI_PROVIDER`
/`GMB_POST_AI_PROVIDER` = one hardcoded provider name). Review Service
remains the ONE persistent provider-configuration source of truth
(`review.ai_provider_configs`, admin-managed); this module reads it via
`ReviewServiceClient` and maps it onto `sendlo_ai.ProviderConfigEntry`
using GMB's OWN LOCAL provider API keys.

CONFIGURATION vs CREDENTIALS — the load-bearing distinction this whole
phase turns on: Review Service's response carries `provider`/`model`/
`enabled`/`priority` ONLY, never a key (see that endpoint's own
docstring). The actual API key for whichever provider Review Service
selected is resolved here from GMB's own environment
(`gmb_openai_api_key` etc.) — a credential never crosses the service
boundary in either direction.

CACHE POLICY: a single process-local, in-memory TTL cache (module-level
singleton `_cache` below) — no Redis, no persistence. Default TTL 60s
(`REVIEW_SERVICE_CONFIG_CACHE_TTL_SECONDS`, see `core/config.py`).
Consistency trade-off, explicit: if an admin changes the global chain in
Review Service, GMB may keep using the previous chain for up to one TTL
window after the change — no cache-invalidation event exists (or is
introduced by this phase) to push updates early.

BOUNDED STALENESS (AI-COMMON-5 FIX-A): on a fetch failure (timeout,
connection error, non-200, malformed body) with an EXPIRED cache, three
zones apply, measured from `_cached_at` (the monotonic time of the last
SUCCESSFUL fetch — a failed fetch never advances it):

  age <= TTL (fresh):
      served with zero network call, not subject to this policy at all.
  TTL < age <= REVIEW_SERVICE_CONFIG_MAX_STALE_SECONDS (stale-but-allowed):
      a refresh is attempted; on failure, the last-known-good value is
      served anyway (a temporary Review Service outage must not itself
      break GMB AI generation).
  age > REVIEW_SERVICE_CONFIG_MAX_STALE_SECONDS (too stale):
      the cached value is no longer trusted — `get_raw_chain` raises
      `ExternalServiceException` instead of serving it, exactly the same
      controlled error as the never-successfully-fetched case. This is a
      hard bound: a configuration this old may no longer reflect Review
      Service's intent (e.g. a provider disabled for cost/safety
      reasons), so "generation unavailable" is preferred over "generation
      running on unbounded-age configuration".

It never silently substitutes `template`, a hardcoded chain, or an
environment-defined alternate provider — the only two outcomes on a
config-retrieval failure are "serve the still-within-policy cached
value" or "raise". See `docs/AI_COMMON_ARCHITECTURE_AUDIT.md` §9/§18 for
the architecture this implements.

SINGLE-FLIGHT + FAILURE COOLDOWN (AI-COMMON-6): AI-COMMON-5/FIX-A left
one operational gap open by design — once the cache expires, EVERY
concurrent caller independently attempted its own Review Service
request, and every failure was retried on the very next call with no
delay. Under concurrent GMB request volume during a Review Service
outage this could both hammer Review Service with duplicate requests and
serialize queued callers behind each other's full network timeout. This
phase closes that gap with two small, process-local additions on
`RemoteProviderConfigCache`:

  - an `asyncio.Lock` (`_refresh_lock`) so only one caller performs the
    actual refresh attempt at a time; every other concurrent caller
    reuses whatever that attempt produces instead of firing its own.
  - a fixed failure cooldown (`REVIEW_SERVICE_CONFIG_REFRESH_FAILURE_COOLDOWN_SECONDS`,
    default 5s) that suppresses further refresh ATTEMPTS for a short
    window right after a real failure, so a steady stream of callers
    during a prolonged outage doesn't turn into a steady stream of
    outbound requests (or a steady stream of callers each queued behind
    the lock waiting out a full timeout).

Neither addition changes the bounded-stale POLICY from FIX-A: cooldown
only ever suppresses whether a refresh is ATTEMPTED, never whether a
cached value is served — `_cached_at` (the staleness clock) is untouched
by cooldown, and the max-stale bound is still enforced on every call
regardless of cooldown state. Both are plain in-process primitives, not
Redis-backed — appropriate because gmb-service runs a single uvicorn
worker per container today (see `Dockerfile`); see
`RemoteProviderConfigCache`'s own docstring for what changes if that
ever stops being true.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

from app.clients.review_service_client import ReviewServiceClient
from app.core.config import Settings, get_settings
from sendlo_ai import IMAGE_CAPABLE_PROVIDERS, ProviderConfigEntry, is_supported_image_model
from sendlo_ai import has_usable_provider as _sendlo_has_usable_provider
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.remote_provider_config")

_KNOWN_PROVIDERS = ("OPENAI", "GEMINI", "XAI")


def api_key_for(settings: Settings, provider: str) -> str:
    """The ONE place GMB maps a provider name to its own local credential
    — shared by both the reply and post consumers (Step 10: one config
    source, not two)."""
    return {
        "OPENAI": settings.gmb_openai_api_key,
        "GEMINI": settings.gmb_gemini_api_key,
        "XAI": settings.gmb_xai_api_key,
    }.get(provider, "")


def _entries_from_raw(settings: Settings, raw: list[dict]) -> list[ProviderConfigEntry]:
    """Maps Review Service's effective chain onto `ProviderConfigEntry`,
    preserving order and priority exactly as received — no re-sorting,
    no silent dropping of an entry Review Service reported as enabled
    (an entry with no local API key simply resolves to an empty
    `api_key`; `sendlo_ai.build_router`'s own, already-established
    semantics are what decide such an entry is unusable, not this
    function — see `sendlo_ai.provider_config`'s docstring).

    AI-COMMON-6: each row's `provider`/`model`/`enabled`/`priority` fields
    are now STRICTLY type-checked (not coerced with `str()`/`bool()`/
    `int()`, which either silently produced a wrong value — e.g.
    `bool("false")` is `True` — or, for `int("not-a-number")`, raised an
    uncaught `ValueError` that would have crashed the request instead of
    following the existing controlled config-unavailable path). A row
    failing any check is dropped, exactly like the pre-existing
    unknown-provider-name and non-dict-row defenses just above/below it —
    one bad row never fails the whole chain or crashes the process. An
    unexpected extra field on a row (e.g. a stray `api_key`) is simply
    never read — `api_key_for` is the only source of credentials here."""
    entries: list[ProviderConfigEntry] = []
    for row in raw:
        if not isinstance(row, dict):
            continue

        provider_raw = row.get("provider")
        if not isinstance(provider_raw, str):
            continue
        provider = provider_raw.strip().upper()
        if provider not in _KNOWN_PROVIDERS:
            # Review Service validates provider names on write
            # (AIProviderConfigService._validate) — this is defensive
            # only, for a genuinely malformed/future response.
            continue

        model = row.get("model")
        if not isinstance(model, str):
            continue

        enabled = row.get("enabled")
        if not isinstance(enabled, bool):
            continue

        priority = row.get("priority")
        # `bool` is a subclass of `int` in Python — excluded explicitly so
        # an `enabled`-shaped value can never be mistaken for a priority.
        if not isinstance(priority, int) or isinstance(priority, bool):
            continue

        entries.append(
            ProviderConfigEntry(
                provider=provider,
                model=model,
                enabled=enabled,
                priority=priority,
                api_key=api_key_for(settings, provider).strip(),
            )
        )
    return entries


def _image_entries_from_raw(settings: Settings, raw: list[dict]) -> list[ProviderConfigEntry]:
    """GMB-10D.3: maps Review Service's effective IMAGE chain onto
    `ProviderConfigEntry`. Same strict per-row validation as the text mapper
    (`_entries_from_raw`), then two IMAGE-specific defensive filters so a row
    that could never be called safely is dropped here, before any adapter or
    network is involved:
      - the provider must be image-capable (never xAI/unknown), and
      - the (provider, model) pair must be in the static image catalog — the
        model is what a Gemini adapter puts in a request path and what selects
        an OpenAI request family, so an id outside the catalog (a row saved
        before a catalog change, a malformed/hostile response) is never used.
    The `model` is taken ONLY from the central row — there is no local model
    setting. The credential comes only from GMB's own local key
    (`api_key_for`); a provider with no local key resolves to an empty key and
    `sendlo_ai` skips it with zero network calls."""
    return [
        e
        for e in _entries_from_raw(settings, raw)
        if e.provider in IMAGE_CAPABLE_PROVIDERS and is_supported_image_model(e.provider, e.model)
    ]


class RemoteProviderConfigCache:
    """One shared instance for both GMB Review-Reply AI and GMB Post AI
    (Step 10) — there is exactly one config source, not two.

    AI-COMMON-6: adds single-flight refresh coordination and a short
    failure cooldown on top of AI-COMMON-5/FIX-A's bounded-stale policy —
    see `get_raw_chain`'s docstring for the full behavior. Both additions
    are process-local (a plain `asyncio.Lock` plus a monotonic timestamp);
    gmb-service runs one uvicorn worker per container today (see
    `Dockerfile`), so this fully closes the refresh-storm gap for the
    current deployment. If gmb-service is ever run with multiple worker
    processes, this coordination would need to move to a
    cross-process/Redis primitive — it would NOT be automatically wrong
    (each process would just run its own independent single-flight +
    cooldown, which is still strictly better than no coordination at
    all), only less effective than a single shared refresh."""

    def __init__(
        self,
        *,
        client: ReviewServiceClient | None = None,
        ttl_seconds: float,
        max_stale_seconds: float,
        failure_cooldown_seconds: float,
        fetch: Callable[[], Awaitable[list[dict] | None]] | None = None,
        entries_builder: Callable[[Settings, list[dict]], list[ProviderConfigEntry]] | None = None,
    ) -> None:
        """`fetch` is the one network call this cache wraps (returns the raw
        chain or `None` on failure). It defaults to `client.get_effective_providers`
        — the text chain, exactly as before GMB-10D.3 — so existing callers are
        unchanged. GMB-10D.3 passes `client.get_effective_image_providers` (and
        an image-aware `entries_builder`) to get a second, fully independent
        cache instance with IDENTICAL TTL / bounded-stale / single-flight /
        cooldown behaviour — one implementation, two chains."""
        if fetch is None:
            if client is None:
                raise ValueError("RemoteProviderConfigCache needs a client or a fetch callable")
            fetch = client.get_effective_providers
        self._client = client
        self._fetch = fetch
        self._entries_builder = entries_builder or _entries_from_raw
        self._ttl = ttl_seconds
        self._max_stale = max_stale_seconds
        self._failure_cooldown = failure_cooldown_seconds
        self._cached_raw: list[dict] | None = None
        self._cached_at: float = 0.0
        self._last_failure_at: float | None = None
        self._refresh_lock = asyncio.Lock()

    def _age(self) -> float:
        """Seconds since the last SUCCESSFUL fetch (`_cached_at`) — a
        failed fetch never advances this clock, so it keeps growing
        across repeated failures exactly as long as Review Service stays
        unreachable. Meaningless when `_cached_raw is None`; callers only
        use it once a cached value exists."""
        return time.monotonic() - self._cached_at

    def _is_fresh(self) -> bool:
        return self._cached_raw is not None and self._age() < self._ttl

    def _is_too_stale(self) -> bool:
        """True once a cached value's age exceeds the bounded stale
        lifetime (AI-COMMON-5 FIX-A) — a cold cache (`_cached_raw is
        None`) is not itself "too stale", it's simply absent; callers
        distinguish those two cases separately."""
        return self._cached_raw is not None and self._age() > self._max_stale

    def _in_failure_cooldown(self) -> bool:
        """True for `_failure_cooldown` seconds after the most recent
        REAL failed fetch attempt (never after a cooldown-skipped one —
        see `get_raw_chain`, which only (re)sets `_last_failure_at` right
        after an attempt actually fails, so this window can't be
        perpetually extended by a steady stream of callers arriving
        during an outage)."""
        return (
            self._last_failure_at is not None
            and (time.monotonic() - self._last_failure_at) < self._failure_cooldown
        )

    async def get_raw_chain(self) -> list[dict]:
        """The effective chain as raw dicts.

        - Fresh (age < TTL): served immediately, zero network call, no
          lock taken at all.
        - Expired but within the bounded stale lifetime (TTL <= age <=
          max_stale): a refresh is attempted (single-flight — see below);
          on failure, the last-known-good copy is served anyway (a
          temporary Review Service outage must not itself break GMB AI
          generation).
        - Expired AND beyond the bounded stale lifetime (age > max_stale):
          a refresh is still attempted (Review Service may have recovered
          right at this call), but on failure the stale copy is no longer
          trusted and `ExternalServiceException` is raised instead —
          identical to the never-successfully-fetched case.

        SINGLE-FLIGHT + COOLDOWN (AI-COMMON-6): concurrent callers that
        all observe an expired cache serialize on `self._refresh_lock`
        rather than each firing an independent HTTP request. The first to
        acquire the lock re-checks freshness (a prior lock-holder may
        have just refreshed) and, only if still expired AND not within
        the post-failure cooldown window, performs the ONE real network
        attempt; every other waiter reuses whatever that attempt just
        produced instead of making its own. This collapses a burst of N
        concurrent requests behind an expired cache into at most one
        Review Service call per cooldown window, and — just as
        importantly — bounds how long the lock itself can queue callers
        during an outage (without cooldown, N queued callers behind the
        lock would each pay a full network-timeout wait in turn instead
        of returning immediately once the first one fails).

        A config-retrieval failure is a controlled domain-level error,
        NEVER fed into ai-lib's provider fallback as though a provider
        itself failed, and NEVER silently answered with a
        hardcoded/template chain."""
        if self._is_fresh():
            return self._cached_raw  # type: ignore[return-value]

        async with self._refresh_lock:
            # Double-checked: another caller may have already refreshed
            # (or already started this cooldown window) while we waited.
            if self._is_fresh():
                return self._cached_raw  # type: ignore[return-value]

            fresh = None
            if not self._in_failure_cooldown():
                fresh = await self._fetch()
                if fresh is not None:
                    self._cached_raw = fresh
                    self._cached_at = time.monotonic()
                    self._last_failure_at = None
                    return fresh
                # A real attempt just failed — (re)start the cooldown
                # clock. Deliberately NOT set in the cooldown-skip branch
                # below, or a steady stream of callers would keep pushing
                # this forward and the cooldown would never expire.
                self._last_failure_at = time.monotonic()
            else:
                logger.warning("remote_provider_config.refresh_skipped_due_to_cooldown")

            if self._cached_raw is not None and not self._is_too_stale():
                logger.warning("remote_provider_config.serving_stale_cache_after_fetch_failure")
                return self._cached_raw

            if self._cached_raw is not None:
                logger.warning("remote_provider_config.stale_cache_exceeded_max_stale_seconds")
            raise ExternalServiceException("AI provider configuration is currently unavailable")

    async def get_entries(self, settings: Settings) -> list[ProviderConfigEntry]:
        raw = await self.get_raw_chain()
        return self._entries_builder(settings, raw)

    def has_any_cached_chain(self) -> bool:
        """Pure, zero-network-call inspection — true iff at least one
        successful fetch has ever populated the cache (fresh, stale, or
        beyond the bounded stale lifetime — doesn't matter for this
        check, it only answers "has a fetch ever succeeded"). A cold
        cache (service just started, nothing fetched yet) reports
        `False` — health does not itself trigger a fetch (see
        `main.py`)."""
        return self._cached_raw is not None

    def peek_usable(self, settings: Settings) -> bool:
        """Zero-network-call health check: true iff the cache currently
        holds a NOT-too-stale value (age <= max_stale) with at least one
        enabled provider that has a local API key configured. Never
        awaits, never fetches. Once a cached value's age exceeds the
        bounded stale lifetime, `get_raw_chain` would refuse to serve it
        on the next failed refresh — so health must stop claiming it
        usable at the same boundary, or a health check could report
        "ready" right up until the next request unexpectedly 502s."""
        if self._cached_raw is None or self._is_too_stale():
            return False
        return _sendlo_has_usable_provider(self._entries_builder(settings, self._cached_raw))


def get_review_service_client(settings: Settings) -> ReviewServiceClient:
    return ReviewServiceClient(settings=settings)


# ----------------------------------------------------------------------
# Module-level singleton — shared by BOTH GMB Review-Reply AI and GMB Post
# AI (Step 10: one config source, not two). Mirrors the existing
# `redis_client`/`google_client` singleton convention (`app/core/redis.py`,
# `app/core/google_client.py`).
# ----------------------------------------------------------------------
_settings = get_settings()
shared_provider_config_cache = RemoteProviderConfigCache(
    client=get_review_service_client(_settings),
    ttl_seconds=_settings.review_service_config_cache_ttl_seconds,
    max_stale_seconds=_settings.review_service_config_max_stale_seconds,
    failure_cooldown_seconds=_settings.review_service_config_refresh_failure_cooldown_seconds,
)


# GMB-10D.3: the IMAGE chain's own cache — a second instance of the SAME class
# (same TTL / max-stale / cooldown settings, same single-flight lock), backed by
# Review Service's separate image-providers/effective endpoint. Independent of
# `shared_provider_config_cache`: an image-config outage or change never touches
# text generation, and a text outage never touches image generation.
shared_image_provider_config_cache = RemoteProviderConfigCache(
    fetch=shared_provider_config_cache._client.get_effective_image_providers,
    entries_builder=_image_entries_from_raw,
    ttl_seconds=_settings.review_service_config_cache_ttl_seconds,
    max_stale_seconds=_settings.review_service_config_max_stale_seconds,
    failure_cooldown_seconds=_settings.review_service_config_refresh_failure_cooldown_seconds,
)
