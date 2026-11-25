"""`/whatsapp/conversations/*` routes (Phase 1C) — authenticated inbox +
manual-reply API. Ownership is enforced entirely inside
`ConversationService` (never trusts a path/body-supplied user id), so every
route here just extracts the JWT-derived `user_id` and delegates.
"""

import uuid

from fastapi import APIRouter, Depends, Query, status

from app.api.deps import get_conversation_service, get_current_user_id, get_unrestricted_user_id
from app.schemas.conversation import (
    ConversationMessageResponse,
    ConversationResponse,
    OutboundSendStatusResponse,
    QueuedOutboundSendResponse,
    SendMessageRequest,
)
from app.services.conversation_service import ConversationService
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter()


@router.get("/whatsapp/conversations")
async def list_conversations(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user_id: uuid.UUID = Depends(get_current_user_id),
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> dict:
    """List the authenticated user's WhatsApp conversations, most recently
    active first. Each item includes `unread_count`/`last_read_at` (WA-1,
    H8) so a client can render unread state from this response alone,
    without needing to have had the realtime WebSocket open."""
    offset = (page - 1) * page_size
    items, total = await conversation_service.list_conversations(user_id=user_id, offset=offset, limit=page_size)
    data = []
    for item in items:
        unread_count = await conversation_service.get_unread_count(item)
        data.append(
            ConversationResponse(
                id=item.id,
                whatsapp_account_id=item.whatsapp_account_id,
                contact_wa_id=item.contact_wa_id,
                contact_name=item.contact_name,
                last_message_at=item.last_message_at,
                last_read_at=item.last_read_at,
                unread_count=unread_count,
                created_at=item.created_at,
            ).model_dump(mode="json")
        )
    return success_response(
        data=data,
        metadata=ResponseMetadata(page=page, page_size=page_size, total=total),
    )


@router.get("/whatsapp/conversations/{conversation_id}/messages")
async def list_conversation_messages(
    conversation_id: uuid.UUID,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    user_id: uuid.UUID = Depends(get_current_user_id),
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> dict:
    """Paginated message history for one conversation, oldest-first within
    the page. 404s (not 403) if the conversation doesn't exist or isn't
    owned by the caller — see `ConversationService.list_messages`."""
    offset = (page - 1) * page_size
    items, total = await conversation_service.list_messages(
        user_id=user_id, conversation_id=conversation_id, offset=offset, limit=page_size
    )
    return success_response(
        data=[ConversationMessageResponse.model_validate(item).model_dump(mode="json") for item in items],
        metadata=ResponseMetadata(page=page, page_size=page_size, total=total),
    )


@router.post("/whatsapp/conversations/{conversation_id}/read")
async def mark_conversation_read(
    conversation_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> dict:
    """Marks a conversation read as of now. 404s (not 403) for a
    nonexistent/not-owned conversation, same posture as every other
    conversation-scoped route. Returns the resulting unread count (0,
    unless a new inbound message arrived in the same instant)."""
    unread_count = await conversation_service.mark_read(user_id=user_id, conversation_id=conversation_id)
    return success_response(data={"unread_count": unread_count}, message="Conversation marked read")


@router.post("/whatsapp/conversations/{conversation_id}/messages", status_code=status.HTTP_201_CREATED)
async def send_conversation_message(
    conversation_id: uuid.UUID,
    payload: SendMessageRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),  # H1 / H-A: creates a send that reaches Meta
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> dict:
    """H3-5-B: durably queues a free-form text reply for asynchronous
    delivery — never calls Meta in this request (see
    `ConversationService.queue_outbound_send`'s own docstring). Returns
    `201` with the durable `whatsapp_outbound_sends` row (status `QUEUED`,
    or whatever an existing row's current status is for an idempotent
    retry — same fixed status code either way, matching how
    `payment-service`'s `POST /checkout/order` already returns `201` for
    both a fresh create and a cached-response retry) — NOT a
    `ConversationMessageResponse`, since no `ConversationMessage` exists
    yet; that's created later by H3-4 reconstruction once a worker actually
    reaches Meta. Ownership (of both the conversation and its underlying
    connected account) and idempotency are enforced inside
    `ConversationService.queue_outbound_send`.

    The old synchronous `send_reply` path (and its own Redis idempotency
    mechanism) is unchanged and still fully tested — it is simply no
    longer reachable from this route.
    """
    outbound_send = await conversation_service.queue_outbound_send(
        user_id=user_id,
        conversation_id=conversation_id,
        text=payload.text,
        idempotency_key=payload.idempotency_key,
    )
    return success_response(
        data=QueuedOutboundSendResponse.model_validate(outbound_send).model_dump(mode="json"),
        message="Message queued",
    )


@router.get("/whatsapp/conversations/{conversation_id}/outbound/{outbound_send_id}")
async def get_outbound_send_status(
    conversation_id: uuid.UUID,
    outbound_send_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> dict:
    """H3-6-E: purely database-backed status read for one outbound send —
    never calls Meta, never triggers H3-4 reconstruction, never mutates
    anything. Ownership is enforced on BOTH `user_id` AND `conversation_id`
    inside `ConversationService.get_outbound_send_status` (never a bare id
    lookup); 404s (not 403) for a nonexistent send, a send belonging to
    another user, or a send belonging to this user under a different
    conversation — same indistinguishable-on-purpose posture as every other
    resource lookup in this router, so a caller can never enumerate another
    user's outbound-send ids by observing a different response per case.
    """
    outbound_send = await conversation_service.get_outbound_send_status(
        user_id=user_id, conversation_id=conversation_id, outbound_send_id=outbound_send_id
    )
    return success_response(
        data=OutboundSendStatusResponse.model_validate(outbound_send).model_dump(mode="json"),
        message="Outbound send status",
    )
