"""Provider-agnostic input/output types for review generation (RC-4).

Plain frozen dataclasses on purpose — no Pydantic model tied to an API
shape, no provider SDK type. Everything the generator needs to write a
review is here; everything it produces comes back in
`ReviewGenerationResult`.

The domain layer builds a `ReviewGenerationInput` entirely from
server-owned records (session, review collection, pinned questionnaire
versions + questions + answers, business context, niche, location). The
client contributes nothing but a session token. Prompt strings live only
inside `providers/`.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class GroundedAnswer:
    """One answered questionnaire question, flattened for grounding.

    `answer_text` is the customer's answer rendered to text: the option
    labels (joined ``", "``) for a SINGLE/MULTI select, or the verbatim
    text for a TEXT question. Only answered questions are included.
    """

    question_prompt: str
    answer_text: str
    kind: str  # a `QuestionKind` value


@dataclass(frozen=True)
class ReviewGenerationInput:
    """The full grounding context for a single review generation.

    Grounded facts — `rating`, `services`, `qa`, `customer_words` — are the
    only things a generated review may assert. The remaining fields are
    *style* guidance (`brand_tone`, `preferred_terminology`, `emphasize`,
    `avoid`, `review_writing_preferences`, `additional_instructions`): they
    steer phrasing and what to mention or omit, and never introduce a
    fact.
    """

    rating: int
    business_name: str
    niche: str | None = None
    location_name: str | None = None
    areas_served: list[str] = field(default_factory=list)
    services: list[str] = field(default_factory=list)  # service display names, server-derived
    qa: list[GroundedAnswer] = field(default_factory=list)  # answered questions only
    customer_words: str | None = None  # review_collections.customer_words (RC-3, immutable)
    # Style guidance from the merged business context (owner ∪ super-admin,
    # super-admin winning per key — RC-1 precedence, reused verbatim).
    brand_tone: str | None = None
    preferred_terminology: dict = field(default_factory=dict)
    emphasize: list[str] = field(default_factory=list)
    avoid: list[str] = field(default_factory=list)
    review_writing_preferences: str | None = None
    additional_instructions: str | None = None
    # `businesses.description` (free text, owner-authored). Deliberately
    # STYLE, never a fact: it commonly names services/amenities the
    # business offers in general, which the customer did not necessarily
    # experience — see `build_review_messages`'s HARD RULES. It steers
    # tone/word choice only and is never added to `review_validation`'s
    # grounded-facts corpus.
    business_description: str | None = None
    # Server-imposed output ceiling (chars). The generator MUST respect it.
    max_chars: int = 1200
    # Kept for forward-compatibility; ALWAYS None in RC-4 — review-service
    # has no staff model / staff selection.
    staff_name: str | None = None


@dataclass(frozen=True)
class ReviewGenerationResult:
    """What a generator returns. `provider` / `model` / token counts are
    persisted on `review.generated_reviews` for reproducibility and abuse
    review; the text is validated (format / length / plausibility) before
    it is stored."""

    text: str
    provider: str
    model: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
