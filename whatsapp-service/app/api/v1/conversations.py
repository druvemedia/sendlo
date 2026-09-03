"""`/whatsapp/conversations/*` routes (Phase 1C) — authenticated inbox +
manual-reply API. Ownership is enforced entirely inside
`ConversationService` (never trusts a path/body-supplied user id), so every
route here just extracts the JWT-derived `user_id` and delegates.
"""

import uuid

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_conversation_service, get_current_user_id
from app.schemas.conversation import ConversationMessageResponse, ConversationResponse, SendMessageRequest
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
    active first."""
    offset = (page - 1) * page_size
    items, total = await conversation_service.list_conversations(user_id=user_id, offset=offset, limit=page_size)
    return success_response(
        data=[ConversationResponse.model_validate(item).model_dump(mode="json") for item in items],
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


@router.post("/whatsapp/conversations/{conversation_id}/messages")
async def send_conversation_message(
    conversation_id: uuid.UUID,
    payload: SendMessageRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> dict:
    """Sends a free-form text reply into an existing conversation. Ownership
    (of both the conversation and its underlying connected account) and
    idempotency are enforced inside `ConversationService.send_reply`."""
    message = await conversation_service.send_reply(
        user_id=user_id,
        conversation_id=conversation_id,
        text=payload.text,
        idempotency_key=payload.idempotency_key,
    )
    return success_response(
        data=ConversationMessageResponse.model_validate(message).model_dump(mode="json"),
        message="Message sent",
    )
