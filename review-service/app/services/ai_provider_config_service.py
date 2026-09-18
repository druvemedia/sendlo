"""AI-1: validation + atomic management of the global provider chain.

Super Admin manages this via `/api/v1/internal/review/ai/providers`. The
service NEVER accepts, stores, or returns an API key — those are
environment secrets. It only manipulates provider / model / enabled /
priority.

Determinism / no-ambiguity rules enforced on every write:
  - `provider` is one of the known `AIProvider` values, at most once.
  - `priority` is a unique non-negative integer (so ordering is total and
    the lowest-priority ENABLED row is unambiguously the default).
  - `model` is a non-empty string (<= 128 chars). Model IDs are NOT
    validated against a provider allow-list — a wrong/deprecated model
    simply fails that provider at request time and the chain falls back.
"""

from __future__ import annotations

from app.models.ai_provider_config import AIProvider, AIProviderConfig
from app.repositories.ai_provider_config_repository import AIProviderConfigRepository
from sendlo_shared.exceptions import ValidationException

_VALID_PROVIDERS = {p.value for p in AIProvider}


class AIProviderConfigService:
    def __init__(self, *, config_repo: AIProviderConfigRepository) -> None:
        self._repo = config_repo

    async def list(self) -> list[AIProviderConfig]:
        return await self._repo.list_all()

    async def list_effective(self) -> list[AIProviderConfig]:
        """AI-COMMON-5: the EFFECTIVE global chain — enabled rows only,
        priority-ascending — for the internal peer-service read (GMB and
        any future consumer). Distinct from `list()` (the admin view,
        which includes disabled rows so an operator can see and re-enable
        them). Delegates to the same `list_enabled()` the real-provider
        `ProviderRouter` itself is built from, so this is genuinely "what
        a caller's request would resolve to," not a second notion of
        effective configuration."""
        return await self._repo.list_enabled()

    async def replace(self, entries: list[dict]) -> list[AIProviderConfig]:
        cleaned = self._validate(entries)
        return await self._repo.replace_all(cleaned)

    # ------------------------------------------------------------------
    @staticmethod
    def _validate(entries: list[dict]) -> list[dict]:
        if not isinstance(entries, list):
            raise ValidationException("providers must be a list")

        seen_providers: set[str] = set()
        seen_priorities: set[int] = set()
        cleaned: list[dict] = []

        for i, raw in enumerate(entries):
            if not isinstance(raw, dict):
                raise ValidationException(f"providers[{i}] must be an object")

            provider = str(raw.get("provider", "")).strip().upper()
            if provider not in _VALID_PROVIDERS:
                raise ValidationException(
                    f"providers[{i}].provider must be one of {sorted(_VALID_PROVIDERS)}"
                )
            if provider in seen_providers:
                raise ValidationException(f"duplicate provider {provider!r}")
            seen_providers.add(provider)

            model = str(raw.get("model", "")).strip()
            if not model or len(model) > 128:
                raise ValidationException(
                    f"providers[{i}].model must be a non-empty string of at most 128 chars"
                )

            priority = raw.get("priority")
            if not isinstance(priority, int) or isinstance(priority, bool) or priority < 0:
                raise ValidationException(
                    f"providers[{i}].priority must be a non-negative integer"
                )
            if priority in seen_priorities:
                raise ValidationException(f"duplicate priority {priority}")
            seen_priorities.add(priority)

            enabled = raw.get("enabled", True)
            if not isinstance(enabled, bool):
                raise ValidationException(f"providers[{i}].enabled must be a boolean")

            # An API key must never be smuggled in through this endpoint.
            for forbidden in ("api_key", "apikey", "key", "secret", "token"):
                if forbidden in raw:
                    raise ValidationException(
                        "API keys are environment secrets and cannot be set through this endpoint"
                    )

            cleaned.append(
                {"provider": provider, "model": model, "enabled": enabled, "priority": priority}
            )

        return cleaned
