"""`/webhook/razorpay` — called by Razorpay, not by Sendlo users; no
Authorization header carried or checked. Verifies signature, stores the
event, returns 200 immediately — no business logic runs before the
response (explicit rule, see `RazorpayWebhookService`/plan review). All
state transitions happen downstream, asynchronously, in
`payment_outbox_worker`.
"""

from fastapi import APIRouter, Depends, Request

from app.api.deps import get_webhook_service
from app.services.webhook_service import RazorpayWebhookService
from sendlo_shared.responses import success_response

router = APIRouter()


@router.post("/razorpay")
async def receive_razorpay_webhook(
    request: Request,
    webhook_service: RazorpayWebhookService = Depends(get_webhook_service),
) -> dict:
    raw_body = await request.body()
    signature_header = request.headers.get("X-Razorpay-Signature")
    provider_event_id = request.headers.get("X-Razorpay-Event-Id")

    event = await webhook_service.handle_webhook(
        raw_body=raw_body, signature_header=signature_header, provider_event_id=provider_event_id
    )
    return success_response(message="ok", data={"received": True, "duplicate": event is None})
