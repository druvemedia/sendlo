"""Provider-agnostic input/output types for **questionnaire draft**
generation (RC-2 AI).

Plain frozen dataclasses — no Pydantic model tied to an API shape, no
provider SDK type. This is the only vocabulary the rest of review-service
knows; a real LLM provider added later under `providers/` maps to/from
these and nothing else changes.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class QuestionnaireGenerationInput:
    """The effective configuration context handed to a questionnaire
    generator. Derived from the merged business context (owner ∪
    super-admin, super-admin winning), the service, and the requester's
    stated objective. Free-text fields are truncated to a configured cap
    before this is built."""

    service_name: str
    service_slug: str
    business_name: str
    niche: str | None = None
    business_description: str | None = None
    location_name: str | None = None
    areas_served: list[str] = field(default_factory=list)
    brand_tone: str | None = None
    preferred_terminology: dict = field(default_factory=dict)
    emphasize: list[str] = field(default_factory=list)
    avoid: list[str] = field(default_factory=list)
    review_writing_preferences: str | None = None
    additional_instructions: str | None = None
    objective: str | None = None
    max_questions: int = 12
    # RC-9: True for a niche's COMBINED questionnaire (one shared set of
    # Q1-Q3 answered regardless of how many services a customer selected),
    # False (default — every existing caller) for the legacy per-service
    # questionnaire. Generators that care about the semantic shape of the
    # 3 questions (main offering / staff / overall — see
    # `TemplateQuestionnaireGenerator`) branch on this; generators that
    # don't (a real LLM steered by `objective` instead) can ignore it.
    combined: bool = False


@dataclass(frozen=True)
class GeneratedOption:
    value: str
    label: str


@dataclass(frozen=True)
class GeneratedQuestion:
    kind: str  # a `QuestionKind` value
    prompt: str
    required: bool = False
    max_length: int | None = None
    options: list[GeneratedOption] = field(default_factory=list)


@dataclass(frozen=True)
class QuestionnaireGenerationResult:
    """What a generator returns. Everything here is persisted on the DRAFT
    `question_set_version` for audit/reproducibility; the questions are
    then run through the same domain validation as manual catalog data
    before the draft is stored."""

    questions: list[GeneratedQuestion]
    provider: str
    model: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
