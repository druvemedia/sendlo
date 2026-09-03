"""Schemas for the public RC-2 questionnaire surface
(`/api/v1/r/{public_token}/...`). No auth."""

from uuid import UUID

from pydantic import BaseModel, Field


class PublicServiceItem(BaseModel):
    id: UUID
    slug: str
    name: str
    description: str | None
    position: int


class PublicServiceListResponse(BaseModel):
    services: list[PublicServiceItem]


class SelectServicesRequest(BaseModel):
    model_config = {"extra": "forbid"}

    session_token: str = Field(min_length=1, max_length=64)
    service_ids: list[UUID] = Field(min_length=1, max_length=50)


class AnswerItem(BaseModel):
    model_config = {"extra": "forbid"}

    question_id: UUID
    option_ids: list[UUID] | None = Field(default=None, max_length=50)
    text: str | None = Field(default=None, max_length=20000)


class SubmitAnswersRequest(BaseModel):
    model_config = {"extra": "forbid"}

    session_token: str = Field(min_length=1, max_length=64)
    answers: list[AnswerItem] = Field(min_length=1, max_length=100)


class CompleteQuestionnaireRequest(BaseModel):
    model_config = {"extra": "forbid"}

    session_token: str = Field(min_length=1, max_length=64)


# --- questionnaire summary (returned by select / get / submit) ---
class QuestionOption(BaseModel):
    id: str
    value: str
    label: str
    position: int


class QuestionItem(BaseModel):
    id: str
    service_id: str | None
    service_slug: str | None
    kind: str
    prompt: str
    position: int
    is_required: bool
    max_length: int | None
    options: list[QuestionOption]
    answer: dict | None


class SelectedServiceItem(BaseModel):
    id: str
    slug: str | None
    name: str | None
    question_set_version_id: str | None
    position: int


class QuestionnaireResponse(BaseModel):
    state: str
    services: list[SelectedServiceItem]
    questions: list[QuestionItem]
    question_count: int
    answered_count: int
    required_remaining: int


class CompleteQuestionnaireResponse(BaseModel):
    state: str
    already_complete: bool
    google_review_url: str | None = None
