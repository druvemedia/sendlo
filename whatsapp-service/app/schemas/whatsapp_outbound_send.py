"""H3-6-D — the response shape for the admin-scoped, read-only `UNKNOWN`
outbound-send investigation endpoint
(`app/api/v1/internal_whatsapp_outbound_send.py`). Deliberately never
includes `access_token` or any other `WhatsAppAccount`/credential field —
same posture as `app/schemas/conversation.py`'s own module docstring.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from app.models.whatsapp_outbound_send import WhatsAppOutboundSend
from app.repositories.whatsapp_outbound_send_repository import classify_unknown_reason


class WhatsAppOutboundSendInvestigationResponse(BaseModel):
    """Every field an operator needs to understand why one specific
    outbound send became `UNKNOWN`, and nothing else — no access tokens,
    no Meta credentials, no fields from a joined `WhatsAppAccount` row.
    `unknown_reason` is a best-effort, non-authoritative hint derived from
    `last_error` (see `classify_unknown_reason`'s own docstring for why it
    is never a substitute for `last_error` itself, which is always also
    returned verbatim).
    """

    id: UUID
    user_id: UUID
    conversation_id: UUID
    status: str
    idempotency_key: str
    text_body: str
    attempt_count: int
    claimed_at: datetime | None
    created_at: datetime
    updated_at: datetime
    next_retry_at: datetime | None
    last_error: str | None
    unknown_reason: str | None
    wa_message_id: str | None
    conversation_message_id: UUID | None
    has_reconstructed_message: bool

    model_config = {"from_attributes": True}

    @classmethod
    def from_outbound_send(cls, outbound_send: WhatsAppOutboundSend) -> "WhatsAppOutboundSendInvestigationResponse":
        return cls(
            id=outbound_send.id,
            user_id=outbound_send.user_id,
            conversation_id=outbound_send.conversation_id,
            status=outbound_send.status.value,
            idempotency_key=outbound_send.idempotency_key,
            text_body=outbound_send.text_body,
            attempt_count=outbound_send.attempt_count,
            claimed_at=outbound_send.claimed_at,
            created_at=outbound_send.created_at,
            updated_at=outbound_send.updated_at,
            next_retry_at=outbound_send.next_retry_at,
            last_error=outbound_send.last_error,
            unknown_reason=classify_unknown_reason(outbound_send.last_error),
            wa_message_id=outbound_send.wa_message_id,
            conversation_message_id=outbound_send.conversation_message_id,
            has_reconstructed_message=outbound_send.conversation_message_id is not None,
        )
