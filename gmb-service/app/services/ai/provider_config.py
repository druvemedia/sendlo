"""AI-COMMON-5: GMB's review-reply provider-selection bridge — now backed
by Review Service's authoritative provider chain
(`remote_provider_config.py`) instead of AI-COMMON-3's temporary,
env-only, single-provider seam.

`has_usable_provider`/`build_router` are now ASYNC (they may need one
network round trip, absorbed by the shared TTL cache) — this is the one
behavior-visible consequence of the seam replacement, and both call sites
(`factory.get_reply_generator`, `app/main.py`'s health check) were
updated accordingly. See `remote_provider_config.py`'s module docstring
for the full architecture (config-vs-credential separation, cache policy,
failure semantics) — this module is a thin, review-reply-specific
wrapper around it, mirroring how `provider_factory.py`/`post_factory.py`
call the exact same `sendlo_ai.build_router`/`has_usable_provider`
functions in review-service.
"""

from __future__ import annotations

from app.core.config import Settings
from app.services.ai.remote_provider_config import shared_provider_config_cache
from sendlo_ai import ProviderRouter
from sendlo_ai import build_router as _build_router
from sendlo_ai import has_usable_provider as _has_usable_provider


async def has_usable_provider(settings: Settings) -> bool:
    """True iff Review Service's effective chain (as currently cached or
    freshly fetched) has at least one enabled provider with a matching
    local `GMB_*_API_KEY`. May perform one network call on a cold/expired
    cache — see `remote_provider_config.RemoteProviderConfigCache`."""
    entries = await shared_provider_config_cache.get_entries(settings)
    return _has_usable_provider(entries)


async def build_router(
    settings: Settings, *, per_provider_seconds: float, chain_seconds: float
) -> ProviderRouter:
    entries = await shared_provider_config_cache.get_entries(settings)
    return _build_router(
        entries, per_provider_seconds=per_provider_seconds, chain_seconds=chain_seconds
    )
