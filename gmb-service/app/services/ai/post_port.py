"""AI-COMMON-4: `GMBPostGenerator` — the abstraction
`GmbPostGenerationService` depends on. Mirrors `port.py`'s
(AI-COMMON-3) shape: a single-method Protocol so the domain service
never imports a provider, an adapter, or `sendlo_ai.ProviderRouter`
directly.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from app.services.ai.post_input import GMBPostGenerationInput, GMBPostGenerationResult


@runtime_checkable
class GMBPostGenerator(Protocol):
    async def generate(self, inputs: GMBPostGenerationInput) -> GMBPostGenerationResult: ...
