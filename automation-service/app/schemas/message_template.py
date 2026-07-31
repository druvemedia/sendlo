"""Request/response schemas for `/message-templates/*`.

Pure shape/length validation lives here; cross-field business validation
(variable extraction/allowlisting) lives in `MessageTemplateService` — same
split as `app/schemas/automation.py`.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.models.enums import MessageTemplateType


class MessageTemplateCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    type: MessageTemplateType = MessageTemplateType.GENERIC
    content: str = Field(min_length=1, max_length=4000)


class MessageTemplateUpdateRequest(BaseModel):
    """All fields optional — only ones the client actually sent are changed."""

    name: str | None = Field(default=None, min_length=1, max_length=255)
    type: MessageTemplateType | None = None
    content: str | None = Field(default=None, min_length=1, max_length=4000)

    model_config = {"extra": "forbid"}


class MessageTemplateResponse(BaseModel):
    id: UUID
    user_id: UUID
    name: str
    type: str
    content: str
    variables: list[str]
    version: int
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
