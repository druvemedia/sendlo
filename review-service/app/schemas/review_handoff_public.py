"""Schemas for the RC-5 public copy / Google-redirect surface
(`/api/v1/r/{public_token}/review/copy|redirect|handoff`). No auth.

The client supplies ONLY `session_token`. Responses expose no internal ids
and never imply that the review was submitted to Google.
"""

from datetime import datetime

from pydantic import BaseModel, Field


class CopyReviewRequest(BaseModel):
    model_config = {"extra": "forbid"}

    session_token: str = Field(min_length=1, max_length=64)


class RedirectReviewRequest(BaseModel):
    model_config = {"extra": "forbid"}

    session_token: str = Field(min_length=1, max_length=64)


class CopyReviewResponse(BaseModel):
    effective_text: str
    char_count: int
    source: str  # "GENERATED" | "EDITED"
    copied_at: datetime | None = None
    copy_count: int


class RedirectReviewResponse(BaseModel):
    google_review_url: str
    redirected_at: datetime | None = None
    redirect_count: int


class HandoffStateResponse(BaseModel):
    copied: bool
    copied_at: datetime | None = None
    copy_count: int = 0
    redirected: bool
    redirected_at: datetime | None = None
    redirect_count: int = 0
    google_review_url_available: bool
