"""Business logic for Meta's webhook verification challenge and incoming
comment events. Routes call this; signature verification, payload parsing,
and dedup all live here so the route itself stays a thin HTTP adapter.

WA-1 (C1) — webhook dedup durability: every `_store_*_if_new` method used to
claim a Redis idempotency key (`acquire_idempotency_lock`, a SETNX) BEFORE
attempting the DB insert. All five handlers for one incoming POST share a
single `AsyncSession` that only commits once, implicitly, at the very end
of the FastAPI dependency's lifecycle (`get_db` -> `Database.get_session`)
— *after* the route function returns, i.e. after every handler has already
run. That meant: if the DB insert for one item raised anything other than
`IntegrityError` (a connection drop, a transient error), or if a *later*
item in the same POST failed and rolled back the whole shared transaction,
the Redis key for an already-"claimed" item was left set with nothing ever
durably stored in Postgres. Meta's retry of the identical payload would
then be silently swallowed by the Redis fast path for up to 24h, with zero
record ever created — the exact "silent inbound-message loss" the audit
flagged as critical. A `RedisClient.acquire_idempotency_lock` failure (Redis
itself unreachable) was *also* uncaught, taking down comment, DM, postback,
AND WhatsApp webhook ingestion for every event type at once, even though
every one of them already has a DB-level unique index that alone is
sufficient for idempotency (see `app/models/event.py`).

The fix inverts the dependency, and is now the invariant for every event
type this service ever ingests:

- Redis is read-only here (`_is_marked_processed`, a plain GET) — a hit
  skips a redundant DB attempt; a miss, OR any Redis error at all, falls
  through to the DB attempt, which is always safe (idempotent via the
  unique index) regardless of Redis's answer. Redis can never again cause
  ingestion to fail.
- Redis is only ever WRITTEN (`_mark_processed`) after `finalize()`'s
  explicit commit has actually succeeded for the whole POST — never
  before. A failure anywhere before that point (this item, or any other
  item in the same POST) means no Redis key was ever set for it, so a
  retry safely re-attempts the DB insert (a correct no-op if it turns out
  the row already exists, a correct fresh insert if it doesn't).
- `create_if_not_duplicate`'s own DB unique constraints remain the sole
  correctness/idempotency authority, exactly as this module's comments
  already claimed before this fix made that claim actually true.

`POST /webhook`'s route MUST call `finalize()` exactly once, with every
`Event` returned by all five `handle_*_webhooks` calls, after all of them
have run and before the response is built — see
`app/api/v1/webhook.py::receive_webhook`.
"""

import hmac
import json

from app.core.config import Settings
from app.models.event import WHATSAPP_OWN_PAYLOAD_VERSION, Event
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
from app.services.payload_parser import item_fingerprint as _fingerprint
from app.services.signature import verify_meta_signature
from sendlo_shared.exceptions import ForbiddenException
from sendlo_shared.logging import get_logger
from sendlo_shared.logging.privacy import fingerprint_ref
from sendlo_shared.redis import RedisClient

logger = get_logger("webhook-service.webhook")

# How long a fingerprint's Redis idempotency lock is held. Comfortably
# longer than Meta's webhook retry window, so a retried delivery is caught
# by the fast path rather than falling through to the DB unique constraint
# on every retry.
IDEMPOTENCY_TTL_SECONDS = 24 * 60 * 60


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
        expected = self._settings.meta_verify_token
        # Constant-time, on bytes (`compare_digest` raises on non-ASCII `str`); an unset token never verifies.
        token_ok = bool(expected) and hmac.compare_digest(
            (verify_token or "").encode("utf-8"), expected.encode("utf-8")
        )
        if mode != "subscribe" or not token_ok or challenge is None:
            raise ForbiddenException("Webhook verification failed")
        return challenge

    async def finalize(self, created_events: list[Event]) -> None:
        """WA-1 (C1): must be called exactly once per `POST /webhook`, after
        every `handle_*_webhooks` call has returned, with the concatenation
        of everything they returned — before the response is built. See
        this module's own docstring for why the ordering here (commit,
        *then* mark) is the actual fix, not an optimization.
        """
        await self._events.commit()
        for event in created_events:
            await self._mark_processed(event.payload_fingerprint)

    async def _is_marked_processed(self, fingerprint: str) -> bool:
        """Read-only fast-path pre-check. Never a claim — a hit means a
        PRIOR request's `finalize()` already committed this fingerprint's
        row, so this one can skip the (safe, idempotent, but redundant) DB
        attempt. A miss, or any Redis error at all, simply falls through to
        that DB attempt — Redis can never cause ingestion to fail, only
        skip a redundant round trip when it's available and warm.
        """
        try:
            return bool(await self._redis.client.get(f"idempotency:webhook_event:{fingerprint}"))
        except Exception as exc:  # noqa: BLE001 - Redis must never gate ingestion, see module docstring
            logger.warning(
                "webhook.redis_precheck_failed",
                extra={"fingerprint_ref": fingerprint_ref(fingerprint), "error_type": type(exc).__name__},
            )
            return False

    async def _mark_processed(self, fingerprint: str) -> None:
        """Best-effort only — called exclusively from `finalize()`, strictly
        after that method's own commit has already succeeded, so a failure
        here can never lose a durably-stored event; it can only cost one
        avoidable DB attempt the next time Meta retries this fingerprint.
        Never raises.
        """
        try:
            await self._redis.client.set(
                f"idempotency:webhook_event:{fingerprint}", "1", ex=IDEMPOTENCY_TTL_SECONDS
            )
        except Exception as exc:  # noqa: BLE001 - best-effort, see docstring
            logger.warning(
                "webhook.redis_mark_processed_failed",
                extra={"fingerprint_ref": fingerprint_ref(fingerprint), "error_type": type(exc).__name__},
            )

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
            event = await self._store_whatsapp_message_if_new(message)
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
            event = await self._store_whatsapp_status_if_new(status)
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

        # Fast path only (WA-1, C1) — never a claim. See module docstring.
        if await self._is_marked_processed(fingerprint):
            logger.info("webhook.duplicate_skipped_redis", extra={"fingerprint_ref": fingerprint_ref(fingerprint)})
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
            logger.info("webhook.duplicate_skipped_db", extra={"fingerprint_ref": fingerprint_ref(fingerprint)})
        return event

    async def _store_message_if_new(self, *, payload: dict, message: ParsedMessage) -> Event | None:
        fingerprint = _fingerprint(message.raw_messaging)

        if await self._is_marked_processed(fingerprint):
            logger.info("webhook.duplicate_skipped_redis", extra={"fingerprint_ref": fingerprint_ref(fingerprint)})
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
            logger.info("webhook.duplicate_skipped_db", extra={"fingerprint_ref": fingerprint_ref(fingerprint)})
        return event

    async def _store_whatsapp_message_if_new(self, message: ParsedWhatsAppMessage) -> Event | None:
        fingerprint = _fingerprint(message.raw_message)

        if await self._is_marked_processed(fingerprint):
            logger.info("webhook.duplicate_skipped_redis", extra={"fingerprint_ref": fingerprint_ref(fingerprint)})
            return None

        event = await self._events.create_if_not_duplicate(
            meta_field=message.meta_field,
            event_version=WHATSAPP_OWN_PAYLOAD_VERSION,
            payload=message.own_payload,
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
            logger.info("webhook.duplicate_skipped_db", extra={"fingerprint_ref": fingerprint_ref(fingerprint)})
        return event

    async def _store_whatsapp_status_if_new(self, status: ParsedWhatsAppStatus) -> Event | None:
        fingerprint = _fingerprint(status.raw_status)

        if await self._is_marked_processed(fingerprint):
            logger.info("webhook.duplicate_skipped_redis", extra={"fingerprint_ref": fingerprint_ref(fingerprint)})
            return None

        event = await self._events.create_if_not_duplicate(
            meta_field=status.meta_field,
            event_version=WHATSAPP_OWN_PAYLOAD_VERSION,
            payload=status.own_payload,
            payload_fingerprint=fingerprint,
            whatsapp_phone_number_id=status.phone_number_id,
            whatsapp_message_id=status.wa_message_id,
            whatsapp_status=status.status,
            whatsapp_status_timestamp=status.status_timestamp,
            whatsapp_failed_reason=status.failed_reason,
        )
        if event is None:
            logger.info("webhook.duplicate_skipped_db", extra={"fingerprint_ref": fingerprint_ref(fingerprint)})
        return event

    async def _store_postback_if_new(self, *, payload: dict, postback: ParsedPostback) -> Event | None:
        fingerprint = _fingerprint(postback.raw_messaging)

        if await self._is_marked_processed(fingerprint):
            logger.info("webhook.duplicate_skipped_redis", extra={"fingerprint_ref": fingerprint_ref(fingerprint)})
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
            logger.info("webhook.duplicate_skipped_db", extra={"fingerprint_ref": fingerprint_ref(fingerprint)})
        return event
