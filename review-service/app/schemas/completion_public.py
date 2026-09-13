"""Schemas for the RC-3 public completion surface
(`/api/v1/r/{public_token}/feedback` and `/words`). No auth.

The client supplies ONLY `session_token` + `text`. Everything else
(business/location/campaign/session ids, rating, route, selected services,
pinned questionnaire versions, answer counts) is derived server-side.

`/words` `text` is OPTIONAL (unlike `/feedback`): the structured
questionnaire answers already ground the AI review, so a customer may
complete the GOOGLE route with no free text at all. Missing/blank text is
normalised to `None` server-side (`CompletionService`), never stored as
`""`.
"""

from datetime import datetime

from pydantic import BaseModel, Field

# First-line guard only — the real per-route limit (private feedback 4000,
# review words 5000) is enforced in `CompletionService` so it stays
# configurable. Matches `AnswerItem.text`'s ceiling.
_TEXT_CEILING = 20000


class SubmitPrivateFeedbackRequest(BaseModel):
    model_config = {"extra": "forbid"}

    session_token: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=_TEXT_CEILING)


class SubmitPrivateFeedbackResponse(BaseModel):
    state: str
    already_submitted: bool
    submitted_at: datetime | None = None


class SubmitWordsRequest(BaseModel):
    model_config = {"extra": "forbid"}

    session_token: str = Field(min_length=1, max_length=64)
    text: str = Field(default="", max_length=_TEXT_CEILING)


class SubmitWordsResponse(BaseModel):
    state: str
    already_collected: bool
    google_review_url: str | None = None
    submitted_at: datetime | None = None
