"""`/webhook` routes. Both are called by Meta, not by Sendlo users — neither
carries (or checks) a Sendlo `Authorization` header.

`GET /webhook` must respond with the *literal* `hub.challenge` value as a
plain-text body (not wrapped in the standard response envelope) — that's
Meta's documented verification handshake, not a Sendlo API convention.
"""

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import PlainTextResponse

from app.api.deps import get_webhook_service
from app.services.webhook_service import MetaWebhookService
from sendlo_shared.responses import success_response

router = APIRouter()


@router.get("/webhook")
async def verify_webhook(
    hub_mode: str | None = Query(default=None, alias="hub.mode"),
    hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
    webhook_service: MetaWebhookService = Depends(get_webhook_service),
) -> PlainTextResponse:
    """Meta's one-time webhook subscription handshake."""
    challenge = webhook_service.verify_challenge(
        mode=hub_mode, verify_token=hub_verify_token, challenge=hub_challenge
    )
    return PlainTextResponse(content=challenge, status_code=200)


@router.post("/webhook/meta")
async def receive_webhook(
    request: Request,
    webhook_service: MetaWebhookService = Depends(get_webhook_service),
) -> dict:
    """Receives Instagram comment notifications. Verifies, stores, returns 200 fast.

    Deliberately does not match/send DMs here — only records a PENDING
    outbox row; the Milestone 6 worker does everything downstream of that.
    """
    raw_body = await request.body()
    signature_header = request.headers.get("X-Hub-Signature-256")

    created_events = await webhook_service.handle_comment_webhooks(
        raw_body=raw_body, signature_header=signature_header
    )
    return success_response(
        message="ok", data={"events_recorded": len(created_events)}
    )
