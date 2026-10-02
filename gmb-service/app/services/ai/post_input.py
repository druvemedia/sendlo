"""AI-COMMON-4: plain, provider-neutral input/output for GMB Business
Profile post generation. Mirrors `input.py`'s (AI-COMMON-3) shape.

Fields split into three provenance tiers, matching `post_prompts.py`'s
HARD RULES: (1) admin-managed business context (`GmbBusinessContext`),
(2) fields the business owner explicitly supplies for THIS post, and
(3) nothing else — generation never invents a fourth tier. `offer_details`/
`event_details` are required by the domain contract when `post_type` is
`OFFER`/`EVENT` respectively (enforced in `GmbPostGenerationService`, not
here — this module is a plain data carrier).

GMB-10C adds a fourth, narrowly-scoped tier: Google-owned LOCATION facts
(`google_category`/`address`/`website_uri`), sourced from `GmbLocation`
itself (the same GMB-2/GMB-10B-1 profile-sync snapshot GMB-10B-2's topic
selection already reads — no new Google call). Deliberately kept
SEPARATE from `category` above (which stays `GmbBusinessContext.category`,
admin-authored) rather than merged into it — same "never silently combine
these two provenances" principle GMB-10B-2 §15 established for topic
selection, applied here to prompt grounding too. `phone_number` is
deliberately NOT included — no current product requirement asks the model
to reference it, and Google's own post-content policy disfavors contact
details in the post body (see `post_validation.py`'s contact-info guard).

GMB-11C adds `services`: the location's own synced Google services (the same
`GmbLocation.service_items` snapshot topic selection reads, reduced to name +
the owner's own Google description), so the model can tell services the
business is actually known to provide apart from general topic knowledge.
Defaults to `[]` so every existing caller stays valid.

GMB-11D adds `recent_posts`: this location's most recent posts (newest
first, bounded — see `GmbPostGenerationService`), used ONLY so the model can
avoid repeating an earlier angle/opening/title/CTA. They are history, never a
source of fact: nothing here feeds the validator's grounding corpus.

GMB-12G-1 adds `topic_is_manual` (input) and `topic_fit` (result): topic/business
RELEVANCE, judged by the model inside the same call. It is a separate question
from factual grounding — a manual topic still feeds the grounding corpus.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.models.enums import GmbPostType


@dataclass(frozen=True)
class BusinessService:
    """One service the business is known to provide (GMB-11C) — only what is
    already persisted on `GmbLocation.service_items`, never raw Google data or
    internal ids."""

    name: str
    description: str | None = None


@dataclass(frozen=True)
class RecentPost:
    """One earlier post at this location (GMB-11D) — its current customer-facing
    text plus its topic identity, nothing else (no ids, storage keys, provider
    data or timestamps; order in the list conveys recency)."""

    post_type: str
    title: str | None
    body: str
    cta_text: str | None
    topic_kind: str | None
    topic_label: str | None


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

    # --- GMB-10C: Google-owned location facts (from `GmbLocation`) ---
    google_category: str | None = None
    address: str | None = None
    website_uri: str | None = None

    # --- GMB-11C: the location's own synced Google services ---
    services: list[BusinessService] = field(default_factory=list)

    # --- GMB-11D: recent posts at this location, newest first (history, not facts) ---
    recent_posts: list[RecentPost] = field(default_factory=list)

    max_chars: int = 1500

    # --- GMB-12G-1: the topic is the owner's own MANUAL topic. Only then is the
    # model's `topic_fit` verdict enforced (a selected service is grounded by
    # definition). Defaults to False so every existing caller stays valid.
    topic_is_manual: bool = False


@dataclass(frozen=True)
class GMBPostGenerationResult:
    title: str | None
    body: str
    cta_text: str | None
    provider: str
    model: str
    prompt_tokens: int | None
    completion_tokens: int | None
    # GMB-12G-1: the model's structured topic/business relevance verdict
    # ("related" | "unrelated"). A non-AI generator always reports "related".
    topic_fit: str = "related"
