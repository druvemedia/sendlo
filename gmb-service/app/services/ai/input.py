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

# GMB-9B bounds on the two free-text inputs the AI (and the validator)
# see. Both are applied ONCE, in `GmbReplyGenerationService._build_input`,
# so the prompt, the template provider and the validator all work from the
# very same bounded text.
MAX_REVIEW_TEXT_CHARS = 4000
MAX_BUSINESS_DESCRIPTION_CHARS = 800


def truncate_text(value: str | None, limit: int) -> str | None:
    """Trim, then bound `value` to at most `limit` characters, cutting at a
    word boundary when one exists in the last fifth of the allowance (never
    mid-word for ordinary prose), else at exactly `limit`. Deterministic and
    idempotent. Returns `None` for `None`/blank input.
    """
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) <= limit:
        return text
    cut = text[:limit]
    boundary = cut.rfind(" ")
    if boundary >= int(limit * 0.8):
        cut = cut[:boundary]
    return cut.rstrip() or None


@dataclass(frozen=True)
class GMBReplyGenerationInput:
    """Everything the reply generator is allowed to ground its output in,
    in two conceptually separate groups (see `prompts.py`):

    CUSTOMER REVIEW DATA — Google-sourced Content, UNTRUSTED (data, never
    instructions): `review_text` (bounded to `MAX_REVIEW_TEXT_CHARS`),
    `star_rating`, and `reviewer_display_name`. After GMB-9B the latter
    means exactly "a reviewer name that is safe to address the reviewer by,
    or `None`" — it is vetted once, by
    `reviewer_name.resolve_reviewer_name`, and is `None` for anonymous
    reviewers or any name that does not look like a plain personal name.
    Nothing else about the review (photo, media, timestamps, Google
    identifiers, the existing Google reply) is ever part of this input.

    BUSINESS CONTEXT — Sendlo-owned, owner-authored: `business_name`
    (resolved by the caller: business-context override, else the location's
    Google-discovered `display_name`, else "our business" — the generator
    never chooses between them), `business_description` (bounded to
    `MAX_BUSINESS_DESCRIPTION_CHARS`), category, tone, instructions,
    forbidden topics, preferred phrases, sign-off, escalation contact and
    language. Each is absent (`None`/empty) when the owner never set it —
    absence must never be treated as permission to invent a fact.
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
    business_description: str | None = None


@dataclass(frozen=True)
class GMBReplyGenerationResult:
    text: str
    provider: str
    model: str
    prompt_tokens: int | None
    completion_tokens: int | None
