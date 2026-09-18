"""AI-COMMON-5: GMB's post-generation provider-selection bridge — now
backed by Review Service's authoritative provider chain
(`remote_provider_config.py`) instead of AI-COMMON-4's temporary,
env-only, single-provider seam.

Identical shape to `provider_config.py` (the review-reply bridge) — both
delegate to the SAME shared `remote_provider_config.shared_provider_config_cache`
singleton (Step 10: one GMB config source, not two independent ones).
`has_usable_provider`/`build_router` are now ASYNC for the same reason as
`provider_config.py`'s.
"""

from __future__ import annotations

from app.core.config import Settings
from app.services.ai.remote_provider_config import shared_provider_config_cache
from sendlo_ai import ProviderRouter
from sendlo_ai import build_router as _build_router
from sendlo_ai import has_usable_provider as _has_usable_provider


async def has_usable_provider(settings: Settings) -> bool:
    entries = await shared_provider_config_cache.get_entries(settings)
    return _has_usable_provider(entries)


async def build_router(
    settings: Settings, *, per_provider_seconds: float, chain_seconds: float
) -> ProviderRouter:
    entries = await shared_provider_config_cache.get_entries(settings)
    return _build_router(
        entries, per_provider_seconds=per_provider_seconds, chain_seconds=chain_seconds
    )
