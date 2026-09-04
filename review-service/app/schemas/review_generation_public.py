"""Schemas for the RC-4 public review-generation surface
(`/api/v1/r/{public_token}/review*`). No auth.

The client supplies ONLY `session_token` (+ `text` for an edit). Rating,
route, services, pinned questionnaire versions, questions, answers, niche,
business context and location are all server-derived — `extra="forbid"`
rejects any attempt to pass them.
"""

from datetime import datetime

from pydantic import BaseModel, Field

_TEXT_CEILING = 20000  # first-line guard; the real limit is review_edit_max_length


class GenerateReviewRequest(BaseModel):
    model_config = {"extra": "forbid"}

    session_token: str = Field(min_length=1, max_length=64)


class SaveReviewEditRequest(BaseModel):
    model_config = {"extra": "forbid"}

    session_token: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=_TEXT_CEILING)


class ReviewPayload(BaseModel):
    generated_text: str | None = None
    edited_text: str | None = None
    effective_text: str | None = None  # edited_text or generated_text
    char_count: int = 0
    provider: str | None = None
    model: str | None = None
    created_at: datetime | None = None
    edited_at: datetime | None = None


class GeneratedReviewResponse(BaseModel):
    status: str  # "ready" | "none" | "failed"
    review: ReviewPayload | None = None
    attempt: int | None = None
    can_regenerate: bool = False
    regenerations_remaining: int = 0
    already_generated: bool = False
