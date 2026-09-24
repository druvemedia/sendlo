"""Provider-neutral, Settings-decoupled provider selection.

This is the one piece of AI-COMMON-1 that is new design rather than a
verbatim copy — a generalized equivalent of review-service's
`app/services/ai/provider_factory.py` (AI-1) that does not import any
consuming service's `Settings` class or DB model. A caller resolves
provider/model/enabled/priority/api_key however it wants (DB row + env
var, local `.env`-only config, a cached cross-service read, ...) and hands
this module a plain list of `ProviderConfigEntry` — everything downstream
is domain- and Settings-agnostic.

`ProviderConfigEntry.enabled` is filtered HERE (in `has_usable_provider`
and `build_router`), unlike review-service's current `provider_factory.py`,
which relies on its caller (`AIProviderConfigRepository.list_enabled()`)
to have already filtered to `enabled=True` rows before calling it. This
package makes no such assumption of its callers — it is safe to pass an
unfiltered entry list. For review-service (which will only ever pass
already-enabled entries once repointed in AI-COMMON-2), this is behavior-
preserving: filtering an already-all-`enabled=True` list changes nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from sendlo_ai.image_router import ImagePlan, ImageRouter
from sendlo_ai.providers.base import ProviderAdapter
from sendlo_ai.providers.image_base import ImageAdapter
from sendlo_ai.router import ProviderPlan, ProviderRouter
from sendlo_shared.logging import get_logger

logger = get_logger("sendlo_ai.provider_config")


class AIProvider(StrEnum):
    """Stable provider identifiers. A consuming service's own DB-backed
    config model (e.g. review-service's `AIProviderConfig`/`AIProvider`) is
    the source of truth for what's actually configured — this enum exists
    only so `default_adapter_factory` has stable string constants to match
    against; it is not a persistence model and carries no DB mapping."""

    OPENAI = "OPENAI"
    GEMINI = "GEMINI"
    XAI = "XAI"


@dataclass(frozen=True)
class ProviderConfigEntry:
    """One provider in a fallback chain, fully resolved by the caller.

    Mirrors review-service's `ai_provider_configs` row shape
    (`provider, model, enabled, priority`, no `is_default` — the lowest-
    priority enabled entry is the default) plus the already-resolved
    `api_key`, since this package never reads an environment variable or a
    database itself (see `docs/AI_COMMON_ARCHITECTURE_AUDIT.md` §10)."""

    provider: str
    model: str
    enabled: bool
    priority: int
    api_key: str


#: (provider name, api_key) -> a ready ProviderAdapter, or None if the
#: provider is unknown or its optional SDK dependency is missing.
AdapterFactory = Callable[[str, str], "ProviderAdapter | None"]


def _default_adapter_factory(provider: str, api_key: str) -> ProviderAdapter | None:
    """Equivalent of review-service's `provider_factory._make_adapter`.
    Lazily imports each SDK so an unrelated provider's optional dependency
    being absent never breaks the others."""
    try:
        if provider == AIProvider.OPENAI.value:
            from sendlo_ai.providers.openai_adapter import OpenAIAdapter

            return OpenAIAdapter(api_key=api_key)
        if provider == AIProvider.GEMINI.value:
            from sendlo_ai.providers.gemini_adapter import GeminiAdapter

            return GeminiAdapter(api_key=api_key)
        if provider == AIProvider.XAI.value:
            from sendlo_ai.providers.openai_adapter import XAIAdapter

            return XAIAdapter(api_key=api_key)
    except ImportError as exc:  # optional SDK missing — treat as unavailable
        logger.warning(
            "ai_provider_config.sdk_missing",
            extra={"provider": provider, "error_type": type(exc).__name__},
        )
        return None
    logger.warning("ai_provider_config.unknown_provider", extra={"provider": provider})
    return None


#: Exposed so a caller can wrap/extend it (e.g. to support a future
#: provider) without having to reimplement the OPENAI/GEMINI/XAI cases.
default_adapter_factory: AdapterFactory = _default_adapter_factory


def has_usable_provider(entries: list[ProviderConfigEntry]) -> bool:
    """True iff at least one ENABLED entry has a non-empty `api_key`. Pure —
    zero network calls, zero SDK imports. Safe to call from a `/health`
    check on every request."""
    return any(e.enabled and e.api_key.strip() for e in entries)


def build_router(
    entries: list[ProviderConfigEntry],
    *,
    per_provider_seconds: float,
    chain_seconds: float,
    adapter_factory: AdapterFactory = default_adapter_factory,
) -> ProviderRouter:
    """Build a `ProviderRouter` from a fallback chain.

    Entries are first filtered to `enabled=True` with a non-empty
    `api_key`, then sorted by ascending `priority` (lower = tried first),
    matching review-service's `AIProviderConfigRepository.list_enabled()`
    ordering contract. A provider whose SDK import fails is skipped (zero
    network calls), never raised. An empty result list is valid — the
    returned router raises `ProviderError(NO_PROVIDER)` when `.run()` is
    called on it, exactly as review-service's current behaviour."""
    usable = sorted(
        (e for e in entries if e.enabled and e.api_key.strip()),
        key=lambda e: e.priority,
    )

    plans: list[ProviderPlan] = []
    for entry in usable:
        adapter = adapter_factory(entry.provider, entry.api_key)
        if adapter is None:
            continue
        plans.append(ProviderPlan(adapter=adapter, model=entry.model))

    return ProviderRouter(
        plans=plans,
        per_provider_seconds=per_provider_seconds,
        chain_seconds=chain_seconds,
    )


# ----------------------------------------------------------------------
# GMB-10D: image-capability provider selection
# ----------------------------------------------------------------------
#: Providers with a real image adapter in this package. XAI (text-only here)
#: and anything unknown are deliberately absent — never faked.
IMAGE_CAPABLE_PROVIDERS = frozenset({AIProvider.OPENAI.value, AIProvider.GEMINI.value})

ImageAdapterFactory = Callable[[str, str], "ImageAdapter | None"]


def provider_supports_images(provider: str) -> bool:
    return provider in IMAGE_CAPABLE_PROVIDERS


def _default_image_adapter_factory(provider: str, api_key: str) -> "ImageAdapter | None":
    """Raises `ProviderError(UNSUPPORTED_CAPABILITY)` for a provider without
    an image adapter; returns None if its optional SDK is missing."""
    from sendlo_ai.errors import AIErrorKind, ProviderError

    try:
        if provider == AIProvider.OPENAI.value:
            from sendlo_ai.providers.openai_image_adapter import OpenAIImageAdapter

            return OpenAIImageAdapter(api_key=api_key)
        if provider == AIProvider.GEMINI.value:
            from sendlo_ai.providers.gemini_image_adapter import GeminiImageAdapter

            return GeminiImageAdapter(api_key=api_key)
    except ImportError as exc:
        logger.warning(
            "ai_provider_config.sdk_missing",
            extra={"provider": provider, "error_type": type(exc).__name__},
        )
        return None
    raise ProviderError(AIErrorKind.UNSUPPORTED_CAPABILITY, provider=provider, detail="image generation")


default_image_adapter_factory: ImageAdapterFactory = _default_image_adapter_factory


def has_usable_image_provider(entries: list[ProviderConfigEntry], models: dict[str, str]) -> bool:
    """True iff some enabled, keyed entry is image-capable AND has an image
    model configured for it. Pure — no SDK import, no network."""
    return any(
        e.enabled and e.api_key.strip() and provider_supports_images(e.provider) and models.get(e.provider, "").strip()
        for e in entries
    )


def build_image_router(
    entries: list[ProviderConfigEntry],
    *,
    models: dict[str, str],
    per_provider_seconds: float,
    chain_seconds: float,
    adapter_factory: ImageAdapterFactory = default_image_adapter_factory,
) -> ImageRouter:
    """Build an `ImageRouter` from the same fallback chain the text router
    uses (same enabled/priority/api_key semantics), keeping only providers
    that support images AND have an image model in `models` ({PROVIDER:
    model}). The chain entry's own `model` is a TEXT model and is never used
    for images. Unsupported/unconfigured providers are skipped, never
    raised; an empty result yields a router whose `.run()` raises
    `ProviderError(NO_PROVIDER)`."""
    from sendlo_ai.errors import AIErrorKind, ProviderError

    usable = sorted(
        (e for e in entries if e.enabled and e.api_key.strip()), key=lambda e: e.priority
    )
    plans: list[ImagePlan] = []
    for entry in usable:
        model = (models.get(entry.provider) or "").strip()
        if not model:
            logger.info("ai_provider_config.no_image_model", extra={"provider": entry.provider})
            continue
        try:
            adapter = adapter_factory(entry.provider, entry.api_key)
        except ProviderError as pe:
            if pe.kind is AIErrorKind.UNSUPPORTED_CAPABILITY:
                logger.info("ai_provider_config.image_unsupported", extra={"provider": entry.provider})
                continue
            raise
        if adapter is None:
            continue
        plans.append(ImagePlan(adapter=adapter, model=model))
    return ImageRouter(plans=plans, per_provider_seconds=per_provider_seconds, chain_seconds=chain_seconds)
