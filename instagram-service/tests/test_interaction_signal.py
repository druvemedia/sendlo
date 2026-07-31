"""Tests for the adapter functions that turn each strongly-typed inbound
event into the small `InteractionSignal` shape `workflow_interaction_consumer`
actually needs — pure data transformation, no DB/Meta calls.
"""

from sendlo_shared.enums import InteractionType
from sendlo_shared.event_bus import InstagramMessageReceivedEvent, InstagramPostbackReceivedEvent

from app.services.interaction_signal import from_message_event, from_postback_event


def test_from_message_event():
    event = InstagramMessageReceivedEvent(
        instagram_account_id="acc-1", sender_id="fan-1", message_id="mid-1", text="READY"
    )

    signal = from_message_event(event)

    assert signal.interaction_id == event.event_id
    assert signal.instagram_account_id == "acc-1"
    assert signal.sender_id == "fan-1"
    assert signal.interaction_type == InteractionType.MESSAGE
    assert signal.payload == "READY"
    assert signal.title is None
    assert signal.occurred_at == event.occurred_at
    assert signal.raw_event is event


def test_from_postback_event():
    event = InstagramPostbackReceivedEvent(
        instagram_account_id="acc-1",
        sender_id="fan-1",
        payload="confirm_follow",
        title="I've Followed You",
        mid="mid-1",
    )

    signal = from_postback_event(event)

    assert signal.interaction_id == event.event_id
    assert signal.instagram_account_id == "acc-1"
    assert signal.sender_id == "fan-1"
    assert signal.interaction_type == InteractionType.POSTBACK
    assert signal.payload == "confirm_follow"
    assert signal.title == "I've Followed You"
    assert signal.occurred_at == event.occurred_at
    assert signal.raw_event is event
