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

from dataclasses import dataclass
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
class ParsedPostback:
    meta_field: str
    instagram_user_id: str | None
    sender_instagram_id: str | None
    postback_mid: str | None
    postback_title: str | None
    postback_payload: str | None
    raw_messaging: dict[str, Any]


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
