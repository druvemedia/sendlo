"""Ingestion of Razorpay webhooks. Verify -> dedupe -> store PENDING row.

Hard rule (explicit per the plan's review): this class does no business
logic at all. State transitions and event publishing happen downstream,
asynchronously, in `payment_outbox_worker` — exact split of
webhook-service's `MetaWebhookService`.
"""

import hashlib
import json

from app.core.config import Settings
from app.models.webhook_event import WebhookEvent
from app.repositories.webhook_event_repository import WebhookEventRepository
from app.services.exceptions import InvalidWebhookSignature
from app.services.signature import verify_razorpay_signature
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.logging import get_logger
from sendlo_shared.logging.privacy import fingerprint_ref
from sendlo_shared.redis import RedisClient

logger = get_logger("payment-service.webhook_service")

# Comfortably longer than Razorpay's own webhook retry window, so a
# retried delivery is caught by the fast path rather than falling through
# to the DB unique constraint on every retry.
IDEMPOTENCY_TTL_SECONDS = 24 * 60 * 60


def _fingerprint(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class RazorpayWebhookService:
    def __init__(
        self, *, settings: Settings, webhook_event_repo: WebhookEventRepository, redis_client: RedisClient
    ) -> None:
        self._settings = settings
        self._events = webhook_event_repo
        self._redis = redis_client

    async def handle_webhook(
        self, *, raw_body: bytes, signature_header: str | None, provider_event_id: str | None
    ) -> WebhookEvent | None:
        """Verify, dedupe, and durably record one Razorpay webhook delivery.

        Returns the stored row, or `None` if it's a duplicate — either way
        the caller should still respond 200 (Razorpay only needs
        acknowledgement, not evidence of a new record).
        """
        if not verify_razorpay_signature(
            payload=raw_body,
            signature_header=signature_header,
            webhook_secret=self._settings.razorpay_webhook_secret,
        ):
            raise InvalidWebhookSignature()

        try:
            payload = json.loads(raw_body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            # A genuinely malformed payload with a valid signature is
            # unlikely to self-correct on retry — surface it rather than
            # silently swallowing a possibly-real payment event.
            raise ValidationException("Malformed webhook payload") from exc

        event_type = payload.get("event", "unknown")
        fingerprint = _fingerprint(payload)

        is_new = await self._redis.acquire_idempotency_lock(
            f"razorpay_webhook:{fingerprint}", ttl_seconds=IDEMPOTENCY_TTL_SECONDS
        )
        if not is_new:
            logger.info("webhook.duplicate_skipped_redis", extra={"fingerprint_ref": fingerprint_ref(fingerprint)})
            return None

        event = await self._events.create_if_not_duplicate(
            event_type=event_type,
            payload=payload,
            payload_fingerprint=fingerprint,
            provider_event_id=provider_event_id,
        )
        if event is None:
            # Redis said "new" but Postgres disagreed — only possible if
            # Redis was flushed/unavailable and let a genuine duplicate
            # through the fast path. The DB constraint is what actually
            # protected us here.
            logger.info("webhook.duplicate_skipped_db", extra={"fingerprint_ref": fingerprint_ref(fingerprint)})
        return event
