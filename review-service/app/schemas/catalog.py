"""Schemas for the admin-service-proxied catalog bulk-upsert
(`PUT /api/v1/internal/review/catalog`)."""

from pydantic import BaseModel, Field

from app.models.enums import QuestionKind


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
