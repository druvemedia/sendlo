"""Schemas for AI questionnaire draft generation / review / publish
(RC-2 AI). Console (`/api/v1/review/...`) and internal
(`/api/v1/internal/review/...`) share the response shapes."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.schemas.business_context import BusinessContextContent


class GenerateOwnerDraftRequest(BaseModel):
    model_config = {"extra": "forbid"}

    objective: str | None = Field(default=None, max_length=2000)


class GenerateAdminDraftRequest(BaseModel):
    model_config = {"extra": "forbid"}

    objective: str | None = Field(default=None, max_length=2000)
    # Niche-level context the admin wants the generator to work from.
    context: BusinessContextContent = Field(default_factory=BusinessContextContent)


class DraftOption(BaseModel):
    id: str
    value: str
    label: str
    position: int


class DraftQuestion(BaseModel):
    id: str
    kind: str
    prompt: str
    position: int
    is_required: bool
    max_length: int | None
    options: list[DraftOption]


class DraftVersionSummary(BaseModel):
    id: UUID
    question_set_id: UUID
    business_id: UUID | None
    version: int
    status: str
    generated_by: str
    generation_provider: str | None
    generation_model: str | None
    generation_input_hash: str | None
    source_version_id: UUID | None
    generated_at: datetime | None
    created_at: datetime

    model_config = {"from_attributes": True}


class DraftVersionResponse(DraftVersionSummary):
    generation_input_snapshot: dict | None
    generation_prompt_tokens: int | None
    generation_completion_tokens: int | None
    question_count: int
    questions: list[DraftQuestion]


class DraftListResponse(BaseModel):
    drafts: list[DraftVersionSummary]


class PublishDraftResponse(BaseModel):
    question_set_version_id: str
    version: int
    status: str
    published_at: datetime | None
    previous_version_id: str | None


class DiscardDraftResponse(BaseModel):
    question_set_version_id: str
    status: str


class PublishedQuestionnaireResponse(BaseModel):
    """GAP-4: the live questionnaire for a (business, service) — always
    `status == "PUBLISHED"`. Deliberately leaner than `DraftVersionResponse`:
    no `generation_provider`/`generation_model`/`generation_input_snapshot`/
    token counts — those are config-time authoring internals an owner
    previewing what their customers will see has no need for."""

    id: UUID
    version: int
    status: str
    is_business_override: bool
    published_at: datetime | None
    question_count: int
    questions: list[DraftQuestion]

    model_config = {"from_attributes": True}


# ----------------------------------------------------------------------
# ORM -> schema mappers. `business_id` lives on the parent QuestionSet, not
# the version, so it's passed explicitly (the caller always knows the
# scope: a path param for the owner route, None for the global route).
# ----------------------------------------------------------------------
def summary_from_version(version, *, business_id) -> DraftVersionSummary:
    return DraftVersionSummary(
        id=version.id,
        question_set_id=version.question_set_id,
        business_id=business_id,
        version=version.version,
        status=version.status.value,
        generated_by=version.generated_by.value,
        generation_provider=version.generation_provider,
        generation_model=version.generation_model,
        generation_input_hash=version.generation_input_hash,
        source_version_id=version.source_version_id,
        generated_at=version.generated_at,
        created_at=version.created_at,
    )


def published_response_from_version(
    version, questions, *, is_business_override: bool
) -> PublishedQuestionnaireResponse:
    return PublishedQuestionnaireResponse(
        id=version.id,
        version=version.version,
        status=version.status.value,
        is_business_override=is_business_override,
        published_at=version.published_at,
        question_count=len(questions),
        questions=[
            DraftQuestion(
                id=str(q.id),
                kind=q.kind.value,
                prompt=q.prompt,
                position=q.position,
                is_required=q.is_required,
                max_length=q.max_length,
                options=[
                    DraftOption(id=str(o.id), value=o.value, label=o.label, position=o.position)
                    for o in q.options
                ],
            )
            for q in questions
        ],
    )


def response_from_version(version, questions, *, business_id) -> DraftVersionResponse:
    return DraftVersionResponse(
        **summary_from_version(version, business_id=business_id).model_dump(),
        generation_input_snapshot=version.generation_input_snapshot,
        generation_prompt_tokens=version.generation_prompt_tokens,
        generation_completion_tokens=version.generation_completion_tokens,
        question_count=len(questions),
        questions=[
            DraftQuestion(
                id=str(q.id),
                kind=q.kind.value,
                prompt=q.prompt,
                position=q.position,
                is_required=q.is_required,
                max_length=q.max_length,
                options=[
                    DraftOption(id=str(o.id), value=o.value, label=o.label, position=o.position)
                    for o in q.options
                ],
            )
            for q in questions
        ],
    )
