"""AI-COMMON-4: plain, provider-neutral input/output for GMB Business
Profile post generation. Mirrors `input.py`'s (AI-COMMON-3) shape.

Fields split into three provenance tiers, matching `post_prompts.py`'s
HARD RULES: (1) admin-managed business context (`GmbBusinessContext`),
(2) fields the business owner explicitly supplies for THIS post, and
(3) nothing else — generation never invents a fourth tier. `offer_details`/
`event_details` are required by the domain contract when `post_type` is
`OFFER`/`EVENT` respectively (enforced in `GmbPostGenerationService`, not
here — this module is a plain data carrier).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.models.enums import GmbPostType


@dataclass(frozen=True)
class GMBPostGenerationInput:
    post_type: GmbPostType

    # --- Tier 1: admin-managed business context ---
    business_name: str
    category: str | None
    description: str | None
    brand_tone: str | None
    brand_instructions: str | None
    forbidden_topics: list[str] = field(default_factory=list)
    preferred_phrases: list[str] = field(default_factory=list)
    sign_off: str | None = None
    language: str = "en"

    # --- Tier 2: owner-supplied, specific to THIS post ---
    topic: str | None = None
    details: str | None = None
    cta_text: str | None = None
    offer_details: str | None = None
    event_details: str | None = None

    max_chars: int = 1500


@dataclass(frozen=True)
class GMBPostGenerationResult:
    title: str | None
    body: str
    cta_text: str | None
    provider: str
    model: str
    prompt_tokens: int | None
    completion_tokens: int | None
