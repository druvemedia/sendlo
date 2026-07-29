"""Business logic for Meta's webhook verification challenge and incoming
comment events. Routes call this; signature verification, payload parsing,
and dedup all live here so the route itself stays a thin HTTP adapter.
"""

import hashlib
import json

from app.core.config import Settings
from app.models.event import Event
from app.repositories.event_repository import EventRepository
from app.services.payload_parser import ParsedComment, parse_comment_events
from app.services.signature import verify_meta_signature
from sendlo_shared.exceptions import ForbiddenException
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient

logger = get_logger("webhook-service.webhook")

# How long a fingerprint's Redis idempotency lock is held. Comfortably
# longer than Meta's webhook retry window, so a retried delivery is caught
# by the fast path rather than falling through to the DB unique constraint
# on every retry.
IDEMPOTENCY_TTL_SECONDS = 24 * 60 * 60


def _fingerprint(change: dict) -> str:
    """SHA-256 over one comment's change payload (not the whole HTTP body —
    see `app/models/event.py` for why the granularity has to be per-comment).
    """
    canonical = json.dumps(change, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class MetaWebhookService:
    def __init__(
        self, *, settings: Settings, event_repo: EventRepository, redis_client: RedisClient
    ) -> None:
        self._settings = settings
        self._events = event_repo
        self._redis = redis_client

    def verify_challenge(
        self, *, mode: str | None, verify_token: str | None, challenge: str | None
    ) -> str:
        """Meta's `GET /webhook` handshake. Returns the challenge to echo back verbatim."""
        if mode != "subscribe" or verify_token != self._settings.meta_verify_token or challenge is None:
            raise ForbiddenException("Webhook verification failed")
        return challenge

    async def handle_comment_webhooks(
        self, *, raw_body: bytes, signature_header: str | None
    ) -> list[Event]:
        """Verify, parse, and durably record every comment change in one POST.

        Returns only the `Event` rows actually created — already-seen
        duplicates are silently skipped, not erred on, since Meta only
        needs a 200 either way.
        """
        if not verify_meta_signature(
            payload=raw_body,
            signature_header=signature_header,
            app_secret=self._settings.meta_app_secret,
        ):
            raise ForbiddenException("Invalid webhook signature")

        payload = json.loads(raw_body)
        comments = parse_comment_events(payload)

        created: list[Event] = []
        for comment in comments:
            event = await self._store_if_new(payload=payload, comment=comment)
            if event is not None:
                created.append(event)
        return created

    async def _store_if_new(self, *, payload: dict, comment: ParsedComment) -> Event | None:
        fingerprint = _fingerprint(comment.raw_change)

        # Fast path: a Redis pre-check avoids a DB round-trip for the common
        # case of Meta retrying a delivery already durably stored.
        is_new = await self._redis.acquire_idempotency_lock(
            f"webhook_event:{fingerprint}", ttl_seconds=IDEMPOTENCY_TTL_SECONDS
        )
        if not is_new:
            logger.info("webhook.duplicate_skipped_redis", extra={"fingerprint": fingerprint})
            return None

        event = await self._events.create_if_not_duplicate(
            meta_field=comment.meta_field,
            payload=payload,
            payload_fingerprint=fingerprint,
            instagram_user_id=comment.instagram_user_id,
            comment_id=comment.comment_id,
            media_id=comment.media_id,
            commenter_instagram_id=comment.commenter_instagram_id,
            comment_text=comment.comment_text,
        )
        if event is None:
            # Redis said "new" but Postgres disagreed — only possible if
            # Redis was flushed/unavailable and let a genuine duplicate
            # through the fast path. The DB constraint is what actually
            # protected us here.
            logger.info("webhook.duplicate_skipped_db", extra={"fingerprint": fingerprint})
        return event
