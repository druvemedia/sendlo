"""Schemas for the admin-service-proxied catalog bulk-upsert
(`PUT /api/v1/internal/review/catalog`) and RC-8's admin-facing catalog
read endpoints (`GET /api/v1/internal/review/catalog/niches[/{niche_id}]`)
— closing the gap where that screen had no way to see or edit an existing
niche's current services / combined-questionnaire state."""

import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from app.models.enums import QuestionKind
from app.schemas.questionnaire_draft import DraftQuestion


class CatalogNicheIn(BaseModel):
    model_config = {"extra": "forbid"}

    slug: str = Field(min_length=1, max_length=120)
    name: str = Field(min_length=1, max_length=255)


class CatalogOptionIn(BaseModel):
    model_config = {"extra": "forbid"}

    value: str = Field(min_length=1, max_length=120)
    label: str = Field(min_length=1, max_length=500)
    position: int = 0


class CatalogQuestionIn(BaseModel):
    model_config = {"extra": "forbid"}

    kind: QuestionKind
    prompt: str = Field(min_length=1, max_length=4000)
    position: int = 0
    required: bool = False
    max_length: int | None = Field(default=None, ge=1, le=50000)
    options: list[CatalogOptionIn] = Field(default_factory=list, max_length=30)


class CatalogQuestionSetIn(BaseModel):
    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1, max_length=255)
    questions: list[CatalogQuestionIn] = Field(min_length=1, max_length=50)


class CatalogServiceIn(BaseModel):
    model_config = {"extra": "forbid"}

    slug: str = Field(min_length=1, max_length=120)
    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=4000)
    position: int = 0
    question_set: CatalogQuestionSetIn | None = None


class CatalogUpsertRequest(BaseModel):
    model_config = {"extra": "forbid"}

    niche: CatalogNicheIn
    services: list[CatalogServiceIn] = Field(min_length=1, max_length=100)


# ----------------------------------------------------------------------
# RC-8: admin-facing catalog read (GET) responses
# ----------------------------------------------------------------------
class NicheAdminSummary(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    is_active: bool
    service_count: int
    has_combined_questionnaire: bool


class NicheAdminListResponse(BaseModel):
    niches: list[NicheAdminSummary]


class NicheAdminServiceItem(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    description: str | None
    position: int
    is_active: bool


class NicheAdminCombinedQuestionnaire(BaseModel):
    question_set_id: uuid.UUID
    version_id: uuid.UUID
    version: int
    status: str
    published_at: datetime | None
    questions: list[DraftQuestion]


class NicheAdminDetailResponse(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    is_active: bool
    services: list[NicheAdminServiceItem]
    # None when this niche has no PUBLISHED combined questionnaire yet —
    # either nothing was ever generated, or a draft exists but hasn't been
    # published (same "live means PUBLISHED, never DRAFT" rule as the
    # existing per-service GAP-4 published-preview endpoint).
    combined_questionnaire: NicheAdminCombinedQuestionnaire | None
