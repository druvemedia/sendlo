"""Admin-facing Review Collector payloads (GAP-1).

Mirrors review-service's real `app/schemas/{ai_provider,catalog,
business_context,questionnaire_draft}.py` shapes exactly — verified against
that source, not assumed. admin-service does not re-implement any business
validation review-service already performs (duplicate niche/service slug,
non-DRAFT publish/discard, empty-draft publish, etc.); review-service
remains authoritative and its rejection surfaces through unchanged via
`ServiceClient`'s status-code mapping. The only thing declared here is
request *shape*, so a malformed admin request 422s locally without a round
trip, exactly like every other admin-service proxy in this file's sibling
schemas (`feature.py`, `plan.py`).
"""

from enum import StrEnum

from pydantic import BaseModel, Field, StrictBool, StrictInt


# ---------------------------------------------------------------- AI providers
# GET/PUT /api/v1/internal/review/ai/providers — review-service
# app/schemas/ai_provider.py `AIProviderConfigEntry`/`AIProviderConfigReplaceRequest`.
# `extra="forbid"` here too: an `api_key` field must 422 before this even
# reaches review-service, not merely be dropped silently downstream.
#
# CONTRACT NOTE (verified live against a real review-service, not visible
# from the Pydantic schema alone): `provider` looks like a free 1-16 char
# string here, matching review-service's OWN request schema exactly — but
# review-service's service/model layer further restricts it to the
# `AIProvider` StrEnum (`OPENAI`/`GEMINI`/`XAI`,
# `review-service/app/models/ai_provider_config.py`). An arbitrary value
# within the length limit (e.g. "template") passes this schema's validation
# but 422s downstream with "must be one of [...]". Deliberately NOT
# re-validated here — same "don't duplicate the authoritative service's
# business rules" convention as `feature.py`'s `type`/`default_value`; the
# 422 still reaches the caller unchanged either way.
class ReviewAIProviderIn(BaseModel):
    model_config = {"extra": "forbid"}

    provider: str = Field(min_length=1, max_length=16)
    model: str = Field(min_length=1, max_length=128)
    enabled: bool = True
    priority: int = Field(ge=0)


class ReviewAIProvidersReplaceRequest(BaseModel):
    model_config = {"extra": "forbid"}

    providers: list[ReviewAIProviderIn] = Field(default_factory=list, max_length=16)


# ------------------------------------------------------------ AI image providers
# GMB-10D.3: GET/PUT /api/v1/internal/review/ai/image-providers — review-service
# app/schemas/ai_provider.py `AIImageProviderConfigEntry`/`...ReplaceRequest`. A
# SEPARATE chain from the text one above. `extra="forbid"` here too so an
# `api_key` 422s before any upstream call. `provider`/`model` validity (an
# image-capable provider, a model from the static image catalog) is
# review-service's authoritative rule — deliberately NOT re-validated here (its
# 422 reaches the caller unchanged, same convention as the text chain). Strict
# bool/int so admin-service never coerces a value review-service would reject.
class ReviewAIImageProviderIn(BaseModel):
    model_config = {"extra": "forbid"}

    provider: str = Field(min_length=1, max_length=16)
    model: str = Field(min_length=1, max_length=100)
    enabled: StrictBool = True
    priority: StrictInt = Field(ge=0)


class ReviewAIImageProvidersReplaceRequest(BaseModel):
    model_config = {"extra": "forbid"}

    providers: list[ReviewAIImageProviderIn] = Field(default_factory=list, max_length=8)


# -------------------------------------------------------------------- Catalog
# PUT /api/v1/internal/review/catalog — review-service app/schemas/catalog.py
# `CatalogUpsertRequest`. No GET exists upstream (documented gap, not proxied).
class ReviewQuestionKind(StrEnum):
    SINGLE_SELECT = "SINGLE_SELECT"
    MULTI_SELECT = "MULTI_SELECT"
    TEXT = "TEXT"


class ReviewCatalogNicheIn(BaseModel):
    model_config = {"extra": "forbid"}

    slug: str = Field(min_length=1, max_length=120)
    name: str = Field(min_length=1, max_length=255)


class ReviewCatalogOptionIn(BaseModel):
    model_config = {"extra": "forbid"}

    value: str = Field(min_length=1, max_length=120)
    label: str = Field(min_length=1, max_length=500)
    position: int = 0


class ReviewCatalogQuestionIn(BaseModel):
    model_config = {"extra": "forbid"}

    kind: ReviewQuestionKind
    prompt: str = Field(min_length=1, max_length=4000)
    position: int = 0
    required: bool = False
    max_length: int | None = Field(default=None, ge=1, le=50000)
    options: list[ReviewCatalogOptionIn] = Field(default_factory=list, max_length=30)


class ReviewCatalogQuestionSetIn(BaseModel):
    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1, max_length=255)
    questions: list[ReviewCatalogQuestionIn] = Field(min_length=1, max_length=50)


class ReviewCatalogServiceIn(BaseModel):
    model_config = {"extra": "forbid"}

    slug: str = Field(min_length=1, max_length=120)
    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=4000)
    position: int = 0
    question_set: ReviewCatalogQuestionSetIn | None = None


class ReviewCatalogUpsertRequest(BaseModel):
    model_config = {"extra": "forbid"}

    niche: ReviewCatalogNicheIn
    services: list[ReviewCatalogServiceIn] = Field(min_length=1, max_length=100)


# ------------------------------------------------------------ Business context
# PUT /api/v1/internal/review/businesses/{id}/context — review-service
# app/schemas/business_context.py `BusinessContextContent`. No GET exists
# upstream (documented gap, not proxied) — an admin can write but not read
# back the current SUPER_ADMIN override through this API today.
class ReviewBusinessContextIn(BaseModel):
    model_config = {"extra": "forbid"}

    brand_tone: str | None = Field(default=None, max_length=255)
    language: str | None = Field(default=None, max_length=16)
    preferred_terminology: dict | None = None
    services: list[str] | None = None
    products: list[str] | None = None
    areas_served: list[str] | None = None
    emphasize: list[str] | None = None
    avoid: list[str] | None = None
    seo_keywords: list[str] | None = None
    review_writing_preferences: str | None = Field(default=None, max_length=8000)
    additional_instructions: str | None = Field(default=None, max_length=8000)


# ------------------------------------------------------- Questionnaire drafts
# POST .../questionnaire-drafts (generate) — review-service
# app/schemas/questionnaire_draft.py `GenerateAdminDraftRequest`. GET (list/one)
# and POST .../publish|discard need no body — no schema for those.
class ReviewGenerateDraftRequest(BaseModel):
    model_config = {"extra": "forbid"}

    objective: str | None = Field(default=None, max_length=2000)
    context: ReviewBusinessContextIn = Field(default_factory=ReviewBusinessContextIn)
