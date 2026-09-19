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
    workflow_status: str | None  # GENERATED | EDITED | APPROVED
    edited_at: datetime | None
    approved_text: str | None
    approved_at: datetime | None


class GmbReplyStatusResponse(BaseModel):
    status: str  # "ready" | "none" | "failed"
    reply: GmbReplyResponse | None = None


class GmbReplyEditRequest(BaseModel):
    reply_text: str = Field(min_length=1)
