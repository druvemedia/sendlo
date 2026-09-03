"""Provider-agnostic input/output types for review generation.

Plain dataclasses on purpose — no Pydantic model tied to an API shape, no
provider SDK type. Everything the generator needs to write a review is
here; everything it produces comes back in `ReviewGenerationResult`.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ReviewGenerationInput:
    """The full prompt context (RC-0 audit §3.7): business context (owner +
    super-admin layers already merged, super-admin winning), niche,
    location, selected services, question answers, staff, the customer's
    own words, and the rating."""

    rating: int
    business_name: str
    niche: str | None = None
    location_name: str | None = None
    services: list[str] = field(default_factory=list)
    answers: dict[str, str] = field(default_factory=dict)
    staff_name: str | None = None
    customer_words: str | None = None
    # The merged business context, as a plain dict (owner ∪ super-admin,
    # super-admin key wins). The generator decides how to use it.
    business_context: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ReviewGenerationResult:
    """What a generator returns. `provider`/`model`/token counts are
    persisted on `review.generated_reviews` (RC-4) for reproducibility and
    abuse review."""

    text: str
    provider: str
    model: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
