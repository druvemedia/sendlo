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
    # null if WhatsApp has not shared the customer's phone number (WA5-1a).
    contact_wa_id: str | None
    contact_name: str | None
    last_message_at: datetime | None
    # `last_read_at` already existed on the `Conversation` model (migration
    # f1a4d7c2b9e3) but was never exposed here — WA-1 (H8): without it (and
    # `unread_count` below) a client had no way to reconstruct unread state
    # from REST alone after a reconnect, only from the realtime
    # `conversation.unread_updated` push (see `app/api/v1/realtime.py`'s
    # module docstring). `model_validate(item)` reads this straight off the
    # ORM attribute, same as every other field here.
    last_read_at: datetime | None
    # NOT an ORM attribute — derived (a COUNT query via
    # `ConversationService.get_unread_count`), not a stored column, so
    # `model_validate(conversation)` alone can never populate it (there is
    # no such attribute to read, and it has no default). Callers must
    # construct this response with `unread_count` passed explicitly — see
    # `app/api/v1/conversations.py::list_conversations`, the only caller.
    unread_count: int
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
    # `ConversationService.send_reply`'s/`queue_outbound_send`'s docstrings.
    idempotency_key: str = Field(min_length=1, max_length=255)


class QueuedOutboundSendResponse(BaseModel):
    """H3-5-B — `POST /whatsapp/conversations/{id}/messages`'s response
    shape. Deliberately NOT `ConversationMessageResponse`: a
    `ConversationMessage` may not exist yet (it's created later, by H3-4
    reconstruction, once a worker actually reaches Meta) — `id` here is the
    durable `whatsapp_outbound_sends.id`, not a `conversation_messages.id`.
    `status` reflects whatever `WhatsAppOutboundSend.status` currently is —
    `QUEUED` for a freshly created row, or the current status of an
    existing row returned for an idempotent retry (see
    `ConversationService.queue_outbound_send`) — never mutated by this
    response itself.
    """

    id: UUID
    conversation_id: UUID
    status: str
    text_body: str
    created_at: datetime

    model_config = {"from_attributes": True}


class OutboundSendStatusResponse(BaseModel):
    """H3-6-E — `GET /whatsapp/conversations/{conversation_id}/outbound/{outbound_send_id}`'s
    response shape: the persisted `WhatsAppOutboundSend` state, faithfully
    (never maps `UNKNOWN`→`FAILED`, `SENDING`→`QUEUED`, or any other
    status), customer-facing. Deliberately omits `user_id` and
    `idempotency_key` — unlike H3-6-D's admin investigation response
    (which includes `user_id` since an admin inspects across users), an
    authenticated customer already knows who they are and never supplied
    an idempotency key through this read-only route.

    `last_error` is returned verbatim, not sanitized — inspected
    (H3-6-E audit) against every current code path that sets it
    (`WhatsAppClient`'s own exception messages, already sanitized at the
    source via `_safe_whatsapp_error_detail`/never-logs-headers; this
    worker's own AMBIGUOUS/stale-recovery messages) and confirmed none of
    them ever contain an access token, credential, or `text_body` — see
    `app/services/whatsapp_client.py`'s own module comment.
    """

    id: UUID
    conversation_id: UUID
    status: str
    text_body: str
    attempt_count: int
    wa_message_id: str | None
    conversation_message_id: UUID | None
    last_error: str | None
    next_retry_at: datetime | None
    claimed_at: datetime | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
