"""Domain enums specific to whatsapp-service."""

from enum import StrEnum


class MessageDirection(StrEnum):
    """Which way a `ConversationMessage` travelled.

    Phase 1B only ever writes INBOUND — OUTBOUND exists now because it's a
    structural fact about what a conversation message even is (not
    speculative future scope), but nothing in this phase constructs one.
    """

    INBOUND = "INBOUND"
    OUTBOUND = "OUTBOUND"
