"""How long undelivered WhatsApp events may keep their content (WA-3), and which part of a webhook is an event's own.

The period counts from `events.created_at`, the time the webhook was stored, and needs no account or routing entry:
content of a number Sendlo no longer knows expires like any other.
"""

from datetime import datetime, timedelta

from app.core.config import Settings
from app.models.event import Event
from app.services.payload_parser import item_fingerprint, parse_whatsapp_message_events, parse_whatsapp_status_events
from sendlo_shared.utils import utcnow


def retention_cutoff(settings: Settings) -> datetime:
    """Received at or before this: expired, never to be delivered. Received after it: may be delivered."""
    return utcnow() - timedelta(days=settings.whatsapp_held_retention_days)


def own_payload(event: Event) -> dict:
    """The part of a stored whole webhook that belongs to `event`; empty if it can't be told which part that is (the
    event's columns, which delivery uses, still have its content)."""
    if event.meta_field == "whatsapp_messages":
        items = [(message.raw_message, message.own_payload) for message in parse_whatsapp_message_events(event.payload)]
    else:
        items = [(status.raw_status, status.own_payload) for status in parse_whatsapp_status_events(event.payload)]
    return next((own for raw, own in items if item_fingerprint(raw) == event.payload_fingerprint), {})
