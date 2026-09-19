"""Request/response schemas for AI-COMMON-3's review-reply generation
endpoints, plus GMB-4's owner edit/approve endpoints.

`GmbReplyResponse` never carries `input_hash`, `input_snapshot`, or
`error_kind` — same principle as review-service's public response for
`generated_reviews`: informational fields only (provider/model/attempt),
never internal diagnostics. Never a token, never a raw Google response,
never a raw AI prompt, never provider internals beyond the already-
approved `provider`/`model` name fields.

GMB-4: `reply_text` is the CURRENT effective draft (the owner's own edit,
if any, else the AI's original output) — see `GmbReplyGenerationService
._outcome`. `approved_text`/`approved_at` are a separate, frozen record of
the last approval and can differ from `reply_text` if the owner edited
again afterward (which reverts `workflow_status` to `EDITED` — see
`GmbReplyWorkflowStatus`'s own docstring).

GMB-5: `published_at`/`publish_error` — `published_at` is set ONLY once
Google's own state is confirmed to match `approved_text` exactly (never
on a bare HTTP 200 alone); `publish_error` is a sanitized message (same
convention as `GmbLocation.profile_sync_error`), never a raw Google
response, never a token. Google's OWN current reply state
(`google_reply_comment`/`google_reply_state`/etc.) is intentionally NOT
duplicated here — it already lives on `GmbReviewResponse`
(`GET /gmb/reviews/{id}`), keeping "what Google shows" and "Sendlo's
workflow state" in two clearly separate places (see
`GmbReplyGenerationService`'s own module docstring).
"""

from datetime import datetime

from pydantic import BaseModel, Field


class GmbReplyResponse(BaseModel):
    attempt: int
    reply_text: str | None
    char_count: int | None
    provider: str | None
    model: str | None
    created_at: datetime
    workflow_status: str | None  # GENERATED | EDITED | APPROVED | PUBLISHED | PUBLISH_FAILED | CONFLICT
    edited_at: datetime | None
    approved_text: str | None
    approved_at: datetime | None
    published_at: datetime | None
    publish_error: str | None


class GmbReplyStatusResponse(BaseModel):
    status: str  # "ready" | "none" | "failed"
    reply: GmbReplyResponse | None = None


class GmbReplyEditRequest(BaseModel):
    reply_text: str = Field(min_length=1)
