"""`InteractionSignal`: the one small shape `workflow_interaction_consumer`
and `WorkflowEngine` actually need from an inbound Instagram event, adapted
from each strongly-typed event rather than replacing them. The typed events
(`InstagramMessageReceivedEvent`, `InstagramPostbackReceivedEvent`) stay
exactly as Meta shaped them — this is the thin boundary between "what Meta
sent" and "what resuming a WAIT_FOR_MESSAGE step needs to know", not a
general-purpose event model. A future `InstagramStoryReplyReceivedEvent`
gets its own adapter function here, not a change to this shape or to the
engine.
"""

from dataclasses import dataclass
from datetime import datetime

from sendlo_shared.enums import InteractionType
from sendlo_shared.event_bus import (
    BaseEvent,
    InstagramMessageReceivedEvent,
    InstagramPostbackReceivedEvent,
)


@dataclass
class InteractionSignal:
    interaction_id: str
    instagram_account_id: str
    sender_id: str
    interaction_type: InteractionType
    payload: str | None
    title: str | None
    occurred_at: datetime
    raw_event: BaseEvent


def from_message_event(event: InstagramMessageReceivedEvent) -> InteractionSignal:
    return InteractionSignal(
        interaction_id=event.event_id,
        instagram_account_id=event.instagram_account_id,
        sender_id=event.sender_id,
        interaction_type=InteractionType.MESSAGE,
        payload=event.text,
        title=None,
        occurred_at=event.occurred_at,
        raw_event=event,
    )


def from_postback_event(event: InstagramPostbackReceivedEvent) -> InteractionSignal:
    return InteractionSignal(
        interaction_id=event.event_id,
        instagram_account_id=event.instagram_account_id,
        sender_id=event.sender_id,
        interaction_type=InteractionType.POSTBACK,
        payload=event.payload,
        title=event.title,
        occurred_at=event.occurred_at,
        raw_event=event,
    )
