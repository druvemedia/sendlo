"""AI-COMMON-3: `GMBReviewReplyGenerator` — the abstraction
`GmbReplyGenerationService` depends on. Mirrors review-service's
`app/services/ai/port.py` shape: a single-method Protocol so the domain
service never imports a provider, an adapter, or `sendlo_ai.ProviderRouter`
directly.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from app.services.ai.input import GMBReplyGenerationInput, GMBReplyGenerationResult


@runtime_checkable
class GMBReviewReplyGenerator(Protocol):
    async def generate(self, inputs: GMBReplyGenerationInput) -> GMBReplyGenerationResult: ...
