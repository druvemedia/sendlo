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
"""

from __future__ import annotations

import time

from app.clients.review_service_client import ReviewServiceClient
from app.core.config import Settings, get_settings
from sendlo_ai import ProviderConfigEntry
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
    function — see `sendlo_ai.provider_config`'s docstring)."""
    entries: list[ProviderConfigEntry] = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        provider = str(row.get("provider", "")).strip().upper()
        if provider not in _KNOWN_PROVIDERS:
            # Review Service validates provider names on write
            # (AIProviderConfigService._validate) — this is defensive
            # only, for a genuinely malformed/future response.
            continue
        entries.append(
            ProviderConfigEntry(
                provider=provider,
                model=str(row.get("model", "")),
                enabled=bool(row.get("enabled", True)),
                priority=int(row.get("priority", 0)),
                api_key=api_key_for(settings, provider).strip(),
            )
        )
    return entries


class RemoteProviderConfigCache:
    """One shared instance for both GMB Review-Reply AI and GMB Post AI
    (Step 10) — there is exactly one config source, not two."""

    def __init__(self, *, client: ReviewServiceClient, ttl_seconds: float, max_stale_seconds: float) -> None:
        self._client = client
        self._ttl = ttl_seconds
        self._max_stale = max_stale_seconds
        self._cached_raw: list[dict] | None = None
        self._cached_at: float = 0.0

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

    async def get_raw_chain(self) -> list[dict]:
        """The effective chain as raw dicts.

        - Fresh (age < TTL): served immediately, zero network call.
        - Expired but within the bounded stale lifetime (TTL <= age <=
          max_stale): a refresh is attempted; on failure, the
          last-known-good copy is served anyway (a temporary Review
          Service outage must not itself break GMB AI generation).
        - Expired AND beyond the bounded stale lifetime (age > max_stale):
          a refresh is still attempted (Review Service may have recovered
          right at this call), but on failure the stale copy is no longer
          trusted and `ExternalServiceException` is raised instead —
          identical to the never-successfully-fetched case.

        A config-retrieval failure is a controlled domain-level error,
        NEVER fed into ai-lib's provider fallback as though a provider
        itself failed, and NEVER silently answered with a
        hardcoded/template chain."""
        if self._is_fresh():
            return self._cached_raw  # type: ignore[return-value]

        fresh = await self._client.get_effective_providers()
        if fresh is not None:
            self._cached_raw = fresh
            self._cached_at = time.monotonic()
            return fresh

        if self._cached_raw is not None and not self._is_too_stale():
            logger.warning("remote_provider_config.serving_stale_cache_after_fetch_failure")
            return self._cached_raw

        if self._cached_raw is not None:
            logger.warning("remote_provider_config.stale_cache_exceeded_max_stale_seconds")
        raise ExternalServiceException("AI provider configuration is currently unavailable")

    async def get_entries(self, settings: Settings) -> list[ProviderConfigEntry]:
        raw = await self.get_raw_chain()
        return _entries_from_raw(settings, raw)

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
        return _sendlo_has_usable_provider(_entries_from_raw(settings, self._cached_raw))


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
)
