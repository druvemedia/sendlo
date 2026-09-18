"""Request/response schemas for AI-COMMON-3's review-reply generation
endpoints.

`GmbReplyResponse` never carries `input_hash`, `input_snapshot`, or
`error_kind` — same principle as review-service's public response for
`generated_reviews`: informational fields only (provider/model/attempt),
never internal diagnostics.
"""

from datetime import datetime

from pydantic import BaseModel


class GmbReplyResponse(BaseModel):
    attempt: int
    reply_text: str | None
    char_count: int | None
    provider: str | None
    model: str | None
    created_at: datetime


class GmbReplyStatusResponse(BaseModel):
    status: str  # "ready" | "none" | "failed"
    reply: GmbReplyResponse | None = None
