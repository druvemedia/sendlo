"""GMB-10D.3: validation + atomic management of the global IMAGE provider chain.

Super Admin manages this via `/api/v1/internal/review/ai/image-providers`. Like
the text service it NEVER accepts, stores or returns an API key — only
provider / model / enabled / priority.

Unlike the text service (which deliberately does not validate model ids), image
models ARE validated against the static catalog in `sendlo_ai.image_catalog`:
image adapters build model-family-specific requests and Gemini places the model
id in the request path, so an arbitrary string is unsafe. Rules on every write:
  - `provider` is an image-capable provider that has catalog models
    (OPENAI / GEMINI today; XAI is text-only and is rejected), at most once;
  - `model` is EXACTLY an id in that provider's catalog (no trimming, no case
    folding, no free text) — so it is never a text-only model, another
    provider's model, or a malformed identifier;
  - `priority` is a unique non-negative integer (total order; lowest enabled is
    the default);
  - `enabled` is a boolean; no secret-looking field may be smuggled in.
"""

from __future__ import annotations

from app.models.ai_image_provider_config import AIImageProviderConfig
from app.repositories.ai_image_provider_config_repository import AIImageProviderConfigRepository
from sendlo_ai import image_catalog_as_dicts, image_providers_in_catalog, is_supported_image_model
from sendlo_shared.exceptions import ValidationException

_FORBIDDEN_FIELDS = ("api_key", "apikey", "key", "secret", "token")


class AIImageProviderConfigService:
    def __init__(self, *, config_repo: AIImageProviderConfigRepository) -> None:
        self._repo = config_repo

    @staticmethod
    def catalog() -> list[dict]:
        """The supported provider -> models catalog (for the admin dropdown)."""
        return image_catalog_as_dicts()

    async def list(self) -> list[AIImageProviderConfig]:
        return await self._repo.list_all()

    async def list_effective(self) -> list[AIImageProviderConfig]:
        """Enabled rows only, priority-ascending — what GMB resolves against.
        Distinct from `list()` (the admin view, which includes disabled rows)."""
        return await self._repo.list_enabled()

    async def replace(self, entries: list[dict]) -> list[AIImageProviderConfig]:
        return await self._repo.replace_all(self._validate(entries))

    # ------------------------------------------------------------------
    @staticmethod
    def _validate(entries: list[dict]) -> list[dict]:
        if not isinstance(entries, list):
            raise ValidationException("providers must be a list")

        valid_providers = set(image_providers_in_catalog())
        seen_providers: set[str] = set()
        seen_priorities: set[int] = set()
        cleaned: list[dict] = []

        for i, raw in enumerate(entries):
            if not isinstance(raw, dict):
                raise ValidationException(f"providers[{i}] must be an object")

            for forbidden in _FORBIDDEN_FIELDS:
                if forbidden in raw:
                    raise ValidationException(
                        "API keys are environment secrets and cannot be set through this endpoint"
                    )

            provider = str(raw.get("provider", "")).strip().upper()
            if provider not in valid_providers:
                raise ValidationException(
                    f"providers[{i}].provider must be an image-capable provider: {sorted(valid_providers)}"
                )
            if provider in seen_providers:
                raise ValidationException(f"duplicate provider {provider!r}")
            seen_providers.add(provider)

            model = raw.get("model")
            if not isinstance(model, str) or not is_supported_image_model(provider, model):
                raise ValidationException(
                    f"providers[{i}].model is not a supported image model for {provider}"
                )

            priority = raw.get("priority")
            if not isinstance(priority, int) or isinstance(priority, bool) or priority < 0:
                raise ValidationException(f"providers[{i}].priority must be a non-negative integer")
            if priority in seen_priorities:
                raise ValidationException(f"duplicate priority {priority}")
            seen_priorities.add(priority)

            enabled = raw.get("enabled", True)
            if not isinstance(enabled, bool):
                raise ValidationException(f"providers[{i}].enabled must be a boolean")

            cleaned.append({"provider": provider, "model": model, "enabled": enabled, "priority": priority})

        return cleaned
