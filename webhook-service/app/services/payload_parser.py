"""Parses Meta's Instagram webhook payload shapes into individual events.

One HTTP POST from Meta can batch multiple `entry` items. Comments and
messages arrive in structurally different shapes under the same `entry[]`
array (`changes[]` vs `messaging[]`, no shared discriminator), so each gets
its own parser/dataclass rather than one merged shape — `parse_comment_events`
-> `ParsedComment`, `parse_message_events` -> `ParsedMessage`. Each flattens
to one row per comment/message, which is the unit `MetaWebhookService`
stores as one `webhook.events` row (dedup/idempotency operates per-item, not
per-HTTP-request).

`parse_comment_events` follows Meta's documented shape, verified against a
fixture built from Meta's docs (no live Meta traffic exercised it directly).
`parse_message_events` was verified against real, live webhook deliveries to
a real connected Instagram Login account.
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any


@dataclass
class ParsedComment:
    meta_field: str
    instagram_user_id: str | None
    comment_id: str | None
    media_id: str | None
    commenter_instagram_id: str | None
    comment_text: str | None
    raw_change: dict[str, Any]


@dataclass
class ParsedMessage:
    meta_field: str
    instagram_user_id: str | None
    sender_instagram_id: str | None
    message_id: str | None
    message_text: str | None
    raw_messaging: dict[str, Any]


@dataclass
class ParsedWhatsAppMessage:
    meta_field: str
    phone_number_id: str | None
    contact_wa_id: str | None
    contact_name: str | None
    contact_user_id: str | None
    contact_username: str | None
    wa_message_id: str | None
    message_type: str | None
    message_text: str | None
    message_timestamp: datetime | None
    raw_message: dict[str, Any]
    own_payload: dict[str, Any]


@dataclass
class ParsedWhatsAppStatus:
    meta_field: str
    phone_number_id: str | None
    wa_message_id: str | None
    status: str | None
    status_timestamp: datetime | None
    failed_reason: str | None
    raw_status: dict[str, Any]
    own_payload: dict[str, Any]


@dataclass
class ParsedPostback:
    meta_field: str
    instagram_user_id: str | None
    sender_instagram_id: str | None
    postback_mid: str | None
    postback_title: str | None
    postback_payload: str | None
    raw_messaging: dict[str, Any]


def item_fingerprint(item: dict) -> str:
    """SHA-256 over one comment `change` or message `messaging` item (not
    the whole HTTP body — see `app/models/event.py` for why the granularity
    has to be per-item).
    """
    canonical = json.dumps(item, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def parse_comment_events(payload: dict) -> list[ParsedComment]:
    """Flatten `payload["entry"][].changes[]` into one `ParsedComment` per change.

    Only `field == "comments"` changes are extracted (all this product
    currently acts on); other fields are silently skipped rather than
    erroring, since Meta may deliver fields this app's webhook subscription
    doesn't act on yet.
    """
    parsed: list[ParsedComment] = []

    for entry in payload.get("entry", []):
        # Under Instagram Login this is the Instagram account's own scoped
        # id directly (Meta no longer routes this through a Facebook Page).
        instagram_user_id = entry.get("id")
        for change in entry.get("changes", []):
            field = change.get("field")
            if field != "comments":
                continue

            value = change.get("value", {})
            from_user = value.get("from", {})
            media = value.get("media", {})

            parsed.append(
                ParsedComment(
                    meta_field=field,
                    instagram_user_id=instagram_user_id,
                    comment_id=value.get("id"),
                    media_id=media.get("id"),
                    commenter_instagram_id=from_user.get("id"),
                    comment_text=value.get("text"),
                    raw_change=change,
                )
            )

    return parsed


def parse_message_events(payload: dict) -> list[ParsedMessage]:
    """Flatten `payload["entry"][].messaging[]` into one `ParsedMessage` per
    inbound DM. A structurally different shape from comments (`messaging`,
    not `changes` — no `field` discriminator at all), so this is a wholly
    separate parser, not a branch inside `parse_comment_events`.

    Confirmed live against a real connected account (Instagram Login),
    unlike `parse_comment_events` which was only ever verified against
    Meta's documented shape.

    A `messaging[]` item is not always an inbound message: Meta delivers
    read receipts (`read`), delivery receipts (`delivery`), and reactions
    under the same field, none of which carry a `message` object — a real
    live test caught one of these (`read`) being misparsed into a
    `ParsedMessage` with a null id/text, which then falsely resumed a
    `WAIT_FOR_MESSAGE` step. Only an item with an actual `message` object is
    parsed; anything else is silently skipped, same as an ignored `field` in
    `parse_comment_events`. Echoes of messages *we* sent (`message.is_echo:
    true`) are a real `message` object but still skipped — not an inbound
    reply to act on.
    """
    parsed: list[ParsedMessage] = []

    for entry in payload.get("entry", []):
        instagram_user_id = entry.get("id")
        for messaging in entry.get("messaging", []):
            message = messaging.get("message")
            if message is None:
                continue
            if message.get("is_echo"):
                continue

            parsed.append(
                ParsedMessage(
                    meta_field="messages",
                    instagram_user_id=instagram_user_id,
                    sender_instagram_id=messaging.get("sender", {}).get("id"),
                    message_id=message.get("mid"),
                    message_text=message.get("text"),
                    raw_messaging=messaging,
                )
            )

    return parsed


def parse_postback_events(payload: dict) -> list[ParsedPostback]:
    """Flatten `payload["entry"][].messaging[]` into one `ParsedPostback` per
    button tap. `postback` is a sibling key to `message` on the same
    `messaging[]` item (never both on one item, per Meta's documented
    shape) — a wholly separate parser from `parse_message_events`, same
    "one parser per payload shape" reasoning as that function's own
    docstring, not a branch inside it.

    Confirmed live: a real Button Template button, sent via Private Reply,
    delivered exactly this shape when tapped (`sender.id`, `recipient.id`,
    `postback.title`, `postback.payload`, `postback.mid`).
    """
    parsed: list[ParsedPostback] = []

    for entry in payload.get("entry", []):
        instagram_user_id = entry.get("id")
        for messaging in entry.get("messaging", []):
            postback = messaging.get("postback")
            if postback is None:
                continue

            parsed.append(
                ParsedPostback(
                    meta_field="messaging_postbacks",
                    instagram_user_id=instagram_user_id,
                    sender_instagram_id=messaging.get("sender", {}).get("id"),
                    postback_mid=postback.get("mid"),
                    postback_title=postback.get("title"),
                    postback_payload=postback.get("payload"),
                    raw_messaging=messaging,
                )
            )

    return parsed


def _whatsapp_own_payload(
    payload: dict, entry: dict, value: dict, *, key: str, item: dict, contact: dict | None
) -> dict[str, Any]:
    """The webhook as Meta would have sent it for this one message or status, in the same shape.

    One POST can carry messages of several numbers and customers. Each is stored as its own event with its own
    retention, so an event must not hold another one's content. Only known keys are copied for the same reason.
    """
    own_value = {name: value[name] for name in ("messaging_product", "metadata") if name in value}
    if contact:
        own_value["contacts"] = [contact]
    own_value[key] = [item]
    own_entry = {name: entry[name] for name in ("id", "time") if name in entry}
    own_entry["changes"] = [{"field": "messages", "value": own_value}]
    return {"object": payload.get("object"), "entry": [own_entry]}


def _identifier(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _whatsapp_contact_of(message: dict, contacts: list[dict]) -> dict:
    """The entry of `contacts[]` about the sender of `message`, by user id or else by phone number. Entries without
    either are never used, nor one with this number but another user id."""
    user_id, wa_id = _identifier(message.get("from_user_id")), _identifier(message.get("from"))
    if user_id:
        for contact in contacts:
            if _identifier(contact.get("user_id")) == user_id:
                return contact
    if wa_id:
        for contact in contacts:
            if _identifier(contact.get("wa_id")) == wa_id and not (user_id and _identifier(contact.get("user_id"))):
                return contact
    return {}


def parse_whatsapp_message_events(payload: dict) -> list[ParsedWhatsAppMessage]:
    """Flatten `payload["entry"][].changes[].value.messages[]` into one
    `ParsedWhatsAppMessage` per inbound message.

    Structurally disjoint from every Instagram parser above: WhatsApp
    delivers inbound messages under `entry[].changes[]` with
    `field=="messages"` (the *same* field name Meta uses for WhatsApp's
    button/interactive events too, and confusingly also the literal string
    Instagram DMs are keyed under internally — see `meta_field="whatsapp_messages"`
    below, chosen specifically to avoid that internal collision), and the
    actual message list lives nested under `value.messages[]`, not at
    `entry[].messaging[]` the way Instagram DMs do. An Instagram-shaped
    payload has no `changes[].field=="messages"` entry at all (Instagram's
    DM shape doesn't use `changes[]`), so this function naturally returns
    an empty list for Instagram payloads and vice versa — no `object`-field
    dispatch needed at the caller.

    Meta's `value` can carry `messages[]` (this function) or `statuses[]`
    (delivery/read receipts — parsed by the sibling `parse_whatsapp_status_events`
    function below, Phase 1C); `"messages" not in value` skips a pure-status
    `changes[]` item without erroring, same "ignore what this pipeline
    doesn't act on" posture as `parse_comment_events`/`parse_message_events`
    skipping fields/shapes they don't recognize.

    Only `type == "text"` messages get an extracted `message_text` — every
    other type (image/audio/video/document/location/interactive/button/...)
    is still recorded (id, sender, type, raw payload) with `message_text=None`,
    per the "ignore unsupported event types safely rather than failing the
    entire webhook" requirement; rich-media extraction is unbuilt (not
    scheduled to a phase yet).
    """
    parsed: list[ParsedWhatsAppMessage] = []

    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            if change.get("field") != "messages":
                continue
            value = change.get("value", {})
            if "messages" not in value:
                continue

            phone_number_id = value.get("metadata", {}).get("phone_number_id")

            for message in value.get("messages", []):
                contact = _whatsapp_contact_of(message, value.get("contacts", []))
                profile = contact.get("profile") or {}
                message_type = message.get("type")
                message_text = message.get("text", {}).get("body") if message_type == "text" else None

                # Malformed/non-numeric timestamp never fails the whole
                # webhook over one unparsable field — the raw value is
                # still preserved in `payload`/`raw_message`.
                message_timestamp = _parse_epoch_timestamp(message.get("timestamp"))

                parsed.append(
                    ParsedWhatsAppMessage(
                        meta_field="whatsapp_messages",
                        phone_number_id=phone_number_id,
                        # Meta leaves `from` out for some customers with a username; `from_user_id` is always there.
                        contact_wa_id=_identifier(message.get("from")) or _identifier(contact.get("wa_id")),
                        contact_name=profile.get("name"),
                        contact_user_id=_identifier(message.get("from_user_id")) or _identifier(contact.get("user_id")),
                        contact_username=_identifier(profile.get("username")),
                        wa_message_id=message.get("id"),
                        message_type=message_type,
                        message_text=message_text,
                        message_timestamp=message_timestamp,
                        raw_message=message,
                        own_payload=_whatsapp_own_payload(
                            payload, entry, value, key="messages", item=message, contact=contact
                        ),
                    )
                )

    return parsed


def _parse_epoch_timestamp(timestamp: Any) -> datetime | None:
    if timestamp is None:
        return None
    try:
        return datetime.fromtimestamp(int(timestamp), tz=timezone.utc)
    except (TypeError, ValueError):
        return None


def parse_whatsapp_status_events(payload: dict) -> list[ParsedWhatsAppStatus]:
    """Flatten `payload["entry"][].changes[].value.statuses[]` into one
    `ParsedWhatsAppStatus` per delivery/read/failure receipt (Phase 1C).

    Same `changes[].field == "messages"` gate as `parse_whatsapp_message_events`
    (Meta delivers both messages and statuses under that one field name,
    disambiguated only by which key — `messages` or `statuses` — is present
    on `value`) — `"statuses" not in value` skips a pure-message `changes[]`
    item without erroring, the mirror image of that function's own
    `"messages" not in value` skip.
    """
    parsed: list[ParsedWhatsAppStatus] = []

    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            if change.get("field") != "messages":
                continue
            value = change.get("value", {})
            if "statuses" not in value:
                continue

            phone_number_id = value.get("metadata", {}).get("phone_number_id")
            contacts_by_wa_id = {
                contact.get("wa_id"): contact for contact in value.get("contacts", []) if contact.get("wa_id")
            }

            for status in value.get("statuses", []):
                errors = status.get("errors") or []
                failed_reason = None
                if errors:
                    first_error = errors[0]
                    failed_reason = first_error.get("title") or first_error.get("message")

                parsed.append(
                    ParsedWhatsAppStatus(
                        meta_field="whatsapp_statuses",
                        phone_number_id=phone_number_id,
                        wa_message_id=status.get("id"),
                        status=status.get("status"),
                        status_timestamp=_parse_epoch_timestamp(status.get("timestamp")),
                        failed_reason=failed_reason,
                        raw_status=status,
                        own_payload=_whatsapp_own_payload(
                            payload,
                            entry,
                            value,
                            key="statuses",
                            item=status,
                            contact=contacts_by_wa_id.get(status.get("recipient_id")),
                        ),
                    )
                )

    return parsed
