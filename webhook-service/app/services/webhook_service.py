"""Business logic for Meta's webhook verification challenge and incoming
comment events. Routes call this; signature verification, payload parsing,
and dedup all live here so the route itself stays a thin HTTP adapter.
"""

import hashlib
import json

from app.core.config import Settings
from app.models.event import Event
from app.repositories.event_repository import EventRepository
from app.services.payload_parser import (
    ParsedComment,
    ParsedMessage,
    ParsedPostback,
    ParsedWhatsAppMessage,
    ParsedWhatsAppStatus,
    parse_comment_events,
    parse_message_events,
    parse_postback_events,
    parse_whatsapp_message_events,
    parse_whatsapp_status_events,
)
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


def _fingerprint(item: dict) -> str:
    """SHA-256 over one comment `change` or message `messaging` item (not
    the whole HTTP body — see `app/models/event.py` for why the granularity
    has to be per-item).
    """
    canonical = json.dumps(item, sort_keys=True, separators=(",", ":"))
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
        payload = self._verify_and_parse(raw_body=raw_body, signature_header=signature_header)
        comments = parse_comment_events(payload)

        created: list[Event] = []
        for comment in comments:
            event = await self._store_comment_if_new(payload=payload, comment=comment)
            if event is not None:
                created.append(event)
        return created

    async def handle_message_webhooks(
        self, *, raw_body: bytes, signature_header: str | None
    ) -> list[Event]:
        """Verify, parse, and durably record every inbound DM in one POST.

        Kept as its own method (not merged into `handle_comment_webhooks`) —
        `entry[].messaging[]` is a structurally different payload shape from
        `entry[].changes[]`, and this is the pipeline the "wait for a fan's
        reply" workflow step depends on, so it deserves to stay independently
        readable/testable from the comment path.
        """
        payload = self._verify_and_parse(raw_body=raw_body, signature_header=signature_header)
        messages = parse_message_events(payload)

        created: list[Event] = []
        for message in messages:
            event = await self._store_message_if_new(payload=payload, message=message)
            if event is not None:
                created.append(event)
        return created

    async def handle_postback_webhooks(
        self, *, raw_body: bytes, signature_header: str | None
    ) -> list[Event]:
        """Verify, parse, and durably record every button tap in one POST.

        A `postback` is a sibling key to `message` on the same
        `messaging[]` item — kept as its own method for the same reason
        `handle_message_webhooks` is separate from `handle_comment_webhooks`.
        """
        payload = self._verify_and_parse(raw_body=raw_body, signature_header=signature_header)
        postbacks = parse_postback_events(payload)

        created: list[Event] = []
        for postback in postbacks:
            event = await self._store_postback_if_new(payload=payload, postback=postback)
            if event is not None:
                created.append(event)
        return created

    async def handle_whatsapp_message_webhooks(
        self, *, raw_body: bytes, signature_header: str | None
    ) -> list[Event]:
        """Verify, parse, and durably record every inbound WhatsApp text
        message in one POST.

        Kept as its own method (not merged into `handle_message_webhooks`) —
        WhatsApp's `entry[].changes[].value.messages[]` is a structurally
        different payload shape from Instagram's `entry[].messaging[]`, same
        "one pipeline, one method" posture as every other handler here.
        """
        payload = self._verify_and_parse(raw_body=raw_body, signature_header=signature_header)
        messages = parse_whatsapp_message_events(payload)

        created: list[Event] = []
        for message in messages:
            event = await self._store_whatsapp_message_if_new(payload=payload, message=message)
            if event is not None:
                created.append(event)
        return created

    async def handle_whatsapp_status_webhooks(
        self, *, raw_body: bytes, signature_header: str | None
    ) -> list[Event]:
        """Verify, parse, and durably record every WhatsApp delivery/read/
        failure status in one POST (Phase 1C). Kept as its own method —
        `value.statuses[]` is a structurally distinct signal from
        `value.messages[]` even though both share the same `changes[].field`
        value, same "one pipeline, one method" posture as every other
        handler here.
        """
        payload = self._verify_and_parse(raw_body=raw_body, signature_header=signature_header)
        statuses = parse_whatsapp_status_events(payload)

        created: list[Event] = []
        for status in statuses:
            event = await self._store_whatsapp_status_if_new(payload=payload, status=status)
            if event is not None:
                created.append(event)
        return created

    def _verify_and_parse(self, *, raw_body: bytes, signature_header: str | None) -> dict:
        if not verify_meta_signature(
            payload=raw_body,
            signature_header=signature_header,
            app_secret=self._settings.meta_app_secret,
        ):
            raise ForbiddenException("Invalid webhook signature")
        return json.loads(raw_body)

    async def _store_comment_if_new(self, *, payload: dict, comment: ParsedComment) -> Event | None:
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

    async def _store_message_if_new(self, *, payload: dict, message: ParsedMessage) -> Event | None:
        fingerprint = _fingerprint(message.raw_messaging)

        is_new = await self._redis.acquire_idempotency_lock(
            f"webhook_event:{fingerprint}", ttl_seconds=IDEMPOTENCY_TTL_SECONDS
        )
        if not is_new:
            logger.info("webhook.duplicate_skipped_redis", extra={"fingerprint": fingerprint})
            return None

        event = await self._events.create_if_not_duplicate(
            meta_field=message.meta_field,
            payload=payload,
            payload_fingerprint=fingerprint,
            instagram_user_id=message.instagram_user_id,
            sender_instagram_id=message.sender_instagram_id,
            message_text=message.message_text,
            meta_message_id=message.message_id,
        )
        if event is None:
            logger.info("webhook.duplicate_skipped_db", extra={"fingerprint": fingerprint})
        return event

    async def _store_whatsapp_message_if_new(
        self, *, payload: dict, message: ParsedWhatsAppMessage
    ) -> Event | None:
        fingerprint = _fingerprint(message.raw_message)

        is_new = await self._redis.acquire_idempotency_lock(
            f"webhook_event:{fingerprint}", ttl_seconds=IDEMPOTENCY_TTL_SECONDS
        )
        if not is_new:
            logger.info("webhook.duplicate_skipped_redis", extra={"fingerprint": fingerprint})
            return None

        event = await self._events.create_if_not_duplicate(
            meta_field=message.meta_field,
            payload=payload,
            payload_fingerprint=fingerprint,
            whatsapp_phone_number_id=message.phone_number_id,
            whatsapp_contact_wa_id=message.contact_wa_id,
            whatsapp_contact_name=message.contact_name,
            whatsapp_message_id=message.wa_message_id,
            whatsapp_message_type=message.message_type,
            whatsapp_message_text=message.message_text,
            whatsapp_message_timestamp=message.message_timestamp,
        )
        if event is None:
            logger.info("webhook.duplicate_skipped_db", extra={"fingerprint": fingerprint})
        return event

    async def _store_whatsapp_status_if_new(
        self, *, payload: dict, status: ParsedWhatsAppStatus
    ) -> Event | None:
        fingerprint = _fingerprint(status.raw_status)

        is_new = await self._redis.acquire_idempotency_lock(
            f"webhook_event:{fingerprint}", ttl_seconds=IDEMPOTENCY_TTL_SECONDS
        )
        if not is_new:
            logger.info("webhook.duplicate_skipped_redis", extra={"fingerprint": fingerprint})
            return None

        event = await self._events.create_if_not_duplicate(
            meta_field=status.meta_field,
            payload=payload,
            payload_fingerprint=fingerprint,
            whatsapp_phone_number_id=status.phone_number_id,
            whatsapp_message_id=status.wa_message_id,
            whatsapp_status=status.status,
            whatsapp_status_timestamp=status.status_timestamp,
            whatsapp_failed_reason=status.failed_reason,
        )
        if event is None:
            logger.info("webhook.duplicate_skipped_db", extra={"fingerprint": fingerprint})
        return event

    async def _store_postback_if_new(self, *, payload: dict, postback: ParsedPostback) -> Event | None:
        fingerprint = _fingerprint(postback.raw_messaging)

        is_new = await self._redis.acquire_idempotency_lock(
            f"webhook_event:{fingerprint}", ttl_seconds=IDEMPOTENCY_TTL_SECONDS
        )
        if not is_new:
            logger.info("webhook.duplicate_skipped_redis", extra={"fingerprint": fingerprint})
            return None

        event = await self._events.create_if_not_duplicate(
            meta_field=postback.meta_field,
            payload=payload,
            payload_fingerprint=fingerprint,
            instagram_user_id=postback.instagram_user_id,
            sender_instagram_id=postback.sender_instagram_id,
            postback_mid=postback.postback_mid,
            postback_title=postback.postback_title,
            postback_payload=postback.postback_payload,
        )
        if event is None:
            logger.info("webhook.duplicate_skipped_db", extra={"fingerprint": fingerprint})
        return event
