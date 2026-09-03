"""Selects the `ReviewGenerator` implementation from settings.

RC-1: intentionally unimplemented. RC-4 dispatches on
`settings.ai_provider` to a concrete client under `providers/` and adds a
`TOKEN_ENCRYPTION_KEY` for the provider key at rest. Nothing outside
`app/services/ai/` changes when it does.
"""

from app.core.config import get_settings
from app.services.ai.port import ReviewGenerator


def get_review_generator() -> ReviewGenerator:
    settings = get_settings()
    raise NotImplementedError(
        "AI review generation is not part of RC-1 "
        f"(REVIEW_AI_PROVIDER={settings.ai_provider!r}). RC-4 wires a provider "
        "under app/services/ai/providers/ behind this factory."
    )
