"""Static, provider-neutral catalog of the IMAGE-generation models Sendlo
supports (GMB-10D.3).

Pure data + pure lookups: no network (never queries a provider's model-list
API), no database, no credentials, no knowledge of who consumes it. A service
that lets an operator choose an image model (Review Service validates the
admin's choice; the admin UI renders its dropdown from the same data) and a
service that runs generation (GMB re-checks defensively) share this ONE list,
so a model that passes validation is, by construction, one the adapters here
know how to call.

Why a catalog and not free text: image adapters build model-FAMILY-specific
requests (OpenAI's GPT image models vs. the legacy DALL-E family take different
parameters) and Gemini places the model id into the request path. An arbitrary
string would either be sent with the wrong request shape or reach that path.

Contents were verified against provider documentation when this phase was
implemented (see docs/AI_COMMON_ARCHITECTURE_AUDIT.md). Adding a model is a
code change here PLUS adapter/test support for its family — deliberately not a
config edit. Deprecated/shut-down models are not listed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

CAPABILITY_IMAGE = "image"

#: Request families the image adapters implement for catalog models.
FAMILY_OPENAI_GPT_IMAGE = "openai-gpt-image"
FAMILY_GEMINI_IMAGE = "gemini-image"

#: A model id is a short lowercase token: no slashes, no dots-only segments,
#: no whitespace. This also keeps a Gemini id (interpolated into the request
#: path by the SDK) from carrying path traversal or URL syntax.
MODEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9.\-]{0,99}$")
MAX_MODEL_ID_LENGTH = 100


@dataclass(frozen=True)
class ImageModelSpec:
    provider: str
    model: str
    label: str
    family: str
    capability: str = CAPABILITY_IMAGE


IMAGE_MODEL_CATALOG: tuple[ImageModelSpec, ...] = (
    ImageModelSpec("OPENAI", "gpt-image-2.5-sunburst", "GPT Image 2.5 Sunburst — editing precision", FAMILY_OPENAI_GPT_IMAGE),
    ImageModelSpec("OPENAI", "gpt-image-2.5-flare", "GPT Image 2.5 Flare — fast, everyday generation", FAMILY_OPENAI_GPT_IMAGE),
    ImageModelSpec("GEMINI", "gemini-3.1-flash-image", "Gemini 3.1 Flash Image — general purpose", FAMILY_GEMINI_IMAGE),
    ImageModelSpec("GEMINI", "gemini-3.1-flash-lite-image", "Gemini 3.1 Flash Lite Image — lowest latency/cost", FAMILY_GEMINI_IMAGE),
    ImageModelSpec("GEMINI", "gemini-3-pro-image", "Gemini 3 Pro Image — complex, professional production", FAMILY_GEMINI_IMAGE),
)


def image_model_spec(provider: str, model: str) -> ImageModelSpec | None:
    """The catalog entry for exactly (provider, model), else `None`.
    Case-sensitive on the model id (ids are lowercase); the provider is
    matched upper-case like every other provider identifier."""
    if not isinstance(provider, str) or not isinstance(model, str):
        return None
    provider = provider.strip().upper()
    for spec in IMAGE_MODEL_CATALOG:
        if spec.provider == provider and spec.model == model:
            return spec
    return None


def is_supported_image_model(provider: str, model: str) -> bool:
    return image_model_spec(provider, model) is not None


def image_models_for(provider: str) -> tuple[ImageModelSpec, ...]:
    provider = (provider or "").strip().upper()
    return tuple(s for s in IMAGE_MODEL_CATALOG if s.provider == provider)


def image_providers_in_catalog() -> tuple[str, ...]:
    seen: list[str] = []
    for spec in IMAGE_MODEL_CATALOG:
        if spec.provider not in seen:
            seen.append(spec.provider)
    return tuple(seen)


def image_catalog_as_dicts() -> list[dict]:
    """JSON-ready `[{provider, models: [{model, label}]}]`, provider-first,
    for a UI dropdown. Contains nothing but the public catalog."""
    return [
        {"provider": p, "models": [{"model": s.model, "label": s.label} for s in image_models_for(p)]}
        for p in image_providers_in_catalog()
    ]
