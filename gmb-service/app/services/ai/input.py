"""AI-COMMON-3: plain, provider-neutral input/output for GMB review-reply
generation. Mirrors review-service's `app/services/ai/input.py` shape.

Every field here is something GMB's own domain code already owns today
(`GmbReview`, `GmbBusinessContext`, `GmbLocation`) — no speculative field
was added "because it might be useful later." See
`docs/AI_COMMON_ARCHITECTURE_AUDIT.md` §4/§13 for the field-by-field
rationale.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class GMBReplyGenerationInput:
    """Everything the reply generator is allowed to ground its output in.

    `business_name` is resolved by the caller (business-context override,
    else the location's own Google-discovered `display_name`) — the
    generator never chooses between the two. `review_text`/`star_rating`/
    `reviewer_display_name` come straight from the synced `GmbReview` row.
    Every other field comes from the admin-managed `GmbBusinessContext`
    row for this location, or is absent (`None`/empty) when that row (or a
    given field on it) was never set — absence must never be treated as
    permission to invent a fact.
    """

    review_text: str | None
    star_rating: int | None
    reviewer_display_name: str | None
    business_name: str
    category: str | None
    brand_tone: str | None
    brand_instructions: str | None
    forbidden_topics: list[str] = field(default_factory=list)
    preferred_phrases: list[str] = field(default_factory=list)
    sign_off: str | None = None
    escalation_contact: str | None = None
    language: str = "en"
    max_chars: int = 1500


@dataclass(frozen=True)
class GMBReplyGenerationResult:
    text: str
    provider: str
    model: str
    prompt_tokens: int | None
    completion_tokens: int | None
