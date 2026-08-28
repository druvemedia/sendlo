"""Request/response schemas for `/whatsapp/conversations/*` (Phase 1C).

Deliberately never includes `access_token` (or any `WhatsAppAccount` field
at all) — a conversation/message response only ever carries conversation-
scoped data.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


class ConversationResponse(BaseModel):
    id: UUID
    whatsapp_account_id: UUID
    contact_wa_id: str
    contact_name: str | None
    last_message_at: datetime | None
    created_at: datetime

    model_config = {"from_attributes": True}


class ConversationMessageResponse(BaseModel):
    id: UUID
    conversation_id: UUID
    direction: str
    wa_message_id: str
    message_type: str
    text_body: str | None
    occurred_at: datetime
    status: str | None
    sent_at: datetime | None
    delivered_at: datetime | None
    read_at: datetime | None
    failed_reason: str | None
    created_at: datetime

    model_config = {"from_attributes": True}


class SendMessageRequest(BaseModel):
    model_config = {"extra": "forbid"}

    text: str = Field(min_length=1, max_length=4096)
    # Client-supplied — the only viable idempotency key for an outbound
    # send, since (unlike inbound webhooks) there is no Meta-assigned
    # natural id until *after* the call succeeds. See
    # `ConversationService.send_reply`'s docstring.
    idempotency_key: str = Field(min_length=1, max_length=255)
