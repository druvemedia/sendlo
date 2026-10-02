"""`/webhook` routes. Both are called by Meta, not by Sendlo users — neither
carries (or checks) a Sendlo `Authorization` header.

`GET /webhook` must respond with the *literal* `hub.challenge` value as a
plain-text body (not wrapped in the standard response envelope) — that's
Meta's documented verification handshake, not a Sendlo API convention.

Meta's App Dashboard configures ONE callback URL for a webhook subscription
and uses it for both verbs: `GET` for the one-time verification handshake,
`POST` for every subsequent event delivery. `POST /webhook` is therefore the
canonical event-receiving route, at the same path as the `GET` above — not
`POST /webhook/meta`, which used to be the only POST route and left the
dashboard's single callback URL 405ing on every real event delivery.
`/webhook/meta` is kept as a thin delegating alias for anything still
pointed at that path; it does not run its own copy of the logic.
"""

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import PlainTextResponse

from app.api.deps import get_webhook_service
from app.services.webhook_service import MetaWebhookService
from sendlo_shared.logging import get_logger
from sendlo_shared.responses import success_response

logger = get_logger("webhook-service.webhook_api")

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


@router.post("/webhook")
async def receive_webhook(
    request: Request,
    webhook_service: MetaWebhookService = Depends(get_webhook_service),
) -> dict:
    """Receives Instagram webhook events at the same URL `GET /webhook`
    verifies — the canonical route. Verifies, stores, returns 200 fast.

    Deliberately does not match/send DMs here — only records a PENDING
    outbox row; the Milestone 6 worker does everything downstream of that.

    WA-1 (C1): `webhook_service.finalize()` is called exactly once here,
    after every `handle_*_webhooks` call, with everything they created —
    it explicitly commits the durable rows and only then marks their
    fingerprints in Redis's fast-path cache. See `MetaWebhookService`'s
    module docstring for why this ordering (and doing it once here, not
    inside each individual handler) is the actual fix for the audit's C1
    finding, not a stylistic change.
    """
    raw_body = await request.body()
    signature_header = request.headers.get("X-Hub-Signature-256")

    logger.info(
        "webhook.request_received",
        extra={
            "path": request.url.path,
            "user_agent": request.headers.get("User-Agent"),
            "content_length": len(raw_body),
            "signature_present": signature_header is not None,
        },
    )

    created_comments = await webhook_service.handle_comment_webhooks(
        raw_body=raw_body, signature_header=signature_header
    )
    created_messages = await webhook_service.handle_message_webhooks(
        raw_body=raw_body, signature_header=signature_header
    )
    created_postbacks = await webhook_service.handle_postback_webhooks(
        raw_body=raw_body, signature_header=signature_header
    )
    created_whatsapp_messages = await webhook_service.handle_whatsapp_message_webhooks(
        raw_body=raw_body, signature_header=signature_header
    )
    created_whatsapp_statuses = await webhook_service.handle_whatsapp_status_webhooks(
        raw_body=raw_body, signature_header=signature_header
    )

    all_created = (
        created_comments + created_messages + created_postbacks + created_whatsapp_messages + created_whatsapp_statuses
    )
    await webhook_service.finalize(all_created)

    return success_response(
        message="ok",
        data={"events_recorded": len(all_created)},
    )


@router.post("/webhook/meta", deprecated=True)
async def receive_webhook_legacy(
    request: Request,
    webhook_service: MetaWebhookService = Depends(get_webhook_service),
) -> dict:
    """Deprecated alias of `POST /webhook`, kept only for anything still
    configured against the old split-path URL. Delegates to the exact same
    handler — no separate logic to keep in sync.
    """
    return await receive_webhook(request, webhook_service)
