"""`/api/v1/internal/whatsapp-outbound-sends/{outbound_send_id}` — H3-6-D:
admin-scoped, READ-ONLY investigation lookup for one `WhatsAppOutboundSend`
row currently in `UNKNOWN`. Gated by the shared `ADMIN_SERVICE_CREDENTIAL`
(`get_admin_service_caller`), not a creator JWT — same internal-network-
only, admin-service-only trust boundary as
`app/api/v1/internal_whatsapp_account.py`'s purge route and
notification-service's `GET /internal/deliveries/{delivery_id}` (the direct
precedent this route's shape mirrors).

Deliberately the ONLY operation this router exposes: no retry, no requeue,
no resend, no status mutation of any kind. `UNKNOWN` remains a terminal
safety state — manual recovery of it is an explicit, separate, not-yet-made
product decision (see the H3-6-A audit's own open question), and this
phase does not resolve it either way. See
`ConversationService.get_unknown_outbound_send_for_investigation`'s own
docstring for why no `user_id` ownership check happens here (the caller is
already admin-service itself, trusted for any user's data, same posture as
the existing purge endpoint).
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_admin_service_caller, get_conversation_service
from app.schemas.whatsapp_outbound_send import WhatsAppOutboundSendInvestigationResponse
from app.services.conversation_service import ConversationService
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()


@router.get("/whatsapp-outbound-sends/{outbound_send_id}")
async def get_unknown_outbound_send(
    outbound_send_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> dict:
    """Returns investigation data for one outbound send — ONLY if it is
    currently `UNKNOWN` (404 for both "doesn't exist" and "exists but isn't
    `UNKNOWN`", same indistinguishable-on-purpose posture as every other
    resource lookup in this service — see
    `ConversationService.get_unknown_outbound_send_for_investigation`'s own
    docstring). Never mutates the row: not `status`, not `attempt_count`,
    not `next_retry_at`, not `last_error`, not `updated_at`.
    """
    outbound_send = await conversation_service.get_unknown_outbound_send_for_investigation(outbound_send_id)
    return success_response(
        data=WhatsAppOutboundSendInvestigationResponse.from_outbound_send(outbound_send).model_dump(mode="json"),
        message="Outbound send investigation data",
    )
