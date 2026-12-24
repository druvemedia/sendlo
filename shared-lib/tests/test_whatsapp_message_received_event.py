"""Phase 1B: `WhatsAppMessageReceivedEvent` must round-trip through
`EVENT_REGISTRY` exactly like every other event — `EventConsumer` looks up
the concrete class purely by `event_name` and calls `.model_validate()` on
the raw dict, so a class missing from the registry (or a class/`event_name`
mismatch) would silently break consumption. Also verifies the
`whatsapp_account` cache contract both sides of it (webhook-service's
outbox worker, whatsapp-service's account service) depend on.
"""

from datetime import datetime, timezone

from sendlo_shared.cache import WhatsAppAccountCacheEntry, whatsapp_account_cache_key
from sendlo_shared.event_bus import EVENT_REGISTRY, WhatsAppMessageReceivedEvent, WhatsAppMessageStatusEvent

_EVENT = WhatsAppMessageReceivedEvent(
    whatsapp_account_id="11111111-1111-1111-1111-111111111111",
    contact_wa_id="15559998888",
    contact_name="Jane Doe",
    wa_message_id="wamid.abc123",
    message_type="text",
    text_body="hi",
    message_timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
)


def test_event_name_is_registered():
    assert EVENT_REGISTRY[_EVENT.event_name] is WhatsAppMessageReceivedEvent


def test_event_round_trips_through_model_dump_and_registry_lookup():
    payload = _EVENT.model_dump(mode="json")
    event_cls = EVENT_REGISTRY[payload["event_name"]]

    rehydrated = event_cls.model_validate(payload)

    assert rehydrated == _EVENT


def test_text_body_and_contact_name_are_optional():
    event = WhatsAppMessageReceivedEvent(
        whatsapp_account_id="acct-1",
        contact_wa_id="15559998888",
        wa_message_id="wamid.image1",
        message_type="image",
        message_timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    assert event.text_body is None
    assert event.contact_name is None


def test_whatsapp_account_cache_key_format():
    assert whatsapp_account_cache_key("phone-123") == "whatsapp_account:by_phone_number_id:phone-123"


def test_whatsapp_account_cache_entry_round_trips():
    entry = WhatsAppAccountCacheEntry(user_id="user-1", whatsapp_account_id="account-1", connected=True)
    rehydrated = WhatsAppAccountCacheEntry.model_validate(entry.model_dump())
    assert rehydrated == entry


_STATUS_EVENT = WhatsAppMessageStatusEvent(
    whatsapp_account_id="11111111-1111-1111-1111-111111111111",
    wa_message_id="wamid.abc123",
    status="delivered",
    status_timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
)


def test_status_event_name_is_registered():
    assert EVENT_REGISTRY[_STATUS_EVENT.event_name] is WhatsAppMessageStatusEvent


def test_status_event_round_trips_through_model_dump_and_registry_lookup():
    payload = _STATUS_EVENT.model_dump(mode="json")
    event_cls = EVENT_REGISTRY[payload["event_name"]]

    rehydrated = event_cls.model_validate(payload)

    assert rehydrated == _STATUS_EVENT


def test_status_event_failed_reason_is_optional():
    event = WhatsAppMessageStatusEvent(
        whatsapp_account_id="acct-1",
        wa_message_id="wamid.x",
        status="failed",
        status_timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    assert event.failed_reason is None


def test_contact_identity_round_trips_without_a_phone_number():
    event = _EVENT.model_copy(
        update={"contact_wa_id": None, "contact_user_id": "US.1349120865530274", "contact_username": "jane.d"}
    )
    assert WhatsAppMessageReceivedEvent.model_validate_json(event.model_dump_json()) == event


def test_event_published_before_user_ids_is_still_accepted():
    old = _EVENT.model_dump(mode="json", exclude={"contact_user_id", "contact_username"})
    event = WhatsAppMessageReceivedEvent.model_validate(old)
    assert (event.contact_wa_id, event.contact_user_id, event.contact_username) == ("15559998888", None, None)
