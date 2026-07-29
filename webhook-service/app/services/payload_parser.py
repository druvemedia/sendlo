"""Parses Meta's Instagram webhook payload shape into individual comment events.

One HTTP POST from Meta can batch multiple `entry` items, each with multiple
`changes` — this flattens that into one `ParsedComment` per comment change,
which is the unit `MetaWebhookService` stores as one `webhook.events` row
(so dedup/idempotency operates per-comment, not per-HTTP-request).

Untested against real Meta traffic — no live Meta app/webhook subscription
exists in this environment (same limitation noted for the Graph API client
in Milestone 4). This follows Meta's documented Instagram webhook payload
shape; `tests/test_payload_parser.py` verifies it against a realistic
fixture payload built from Meta's public documentation examples.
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
