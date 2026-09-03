"""The `ReviewGenerator` port — the only AI surface the rest of
review-service is allowed to know about."""

from typing import Protocol, runtime_checkable

from app.services.ai.input import ReviewGenerationInput, ReviewGenerationResult


@runtime_checkable
class ReviewGenerator(Protocol):
    """Turns a `ReviewGenerationInput` into a drafted review. RC-4 provides
    an implementation under `providers/`; a later platform AI service can
    replace it behind `factory.py` with no change to any caller."""

    async def generate(self, inputs: ReviewGenerationInput) -> ReviewGenerationResult: ...
