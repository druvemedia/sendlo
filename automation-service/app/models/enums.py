"""Domain enums specific to automation-service."""

from enum import StrEnum


class MatchType(StrEnum):
    """How an automation's `keyword` is compared against incoming comment text."""

    EXACT = "EXACT"
    CONTAINS = "CONTAINS"
    STARTS_WITH = "STARTS_WITH"
    ENDS_WITH = "ENDS_WITH"
    REGEX = "REGEX"


class TriggerType(StrEnum):
    """What kind of Instagram event can trigger an automation.

    Only `COMMENT` exists today (this product's whole premise); modeled as
    an enum rather than assumed so a future trigger (e.g. story replies)
    is a data migration, not a schema one.
    """

    COMMENT = "COMMENT"


class ActionType(StrEnum):
    """What an automation does once matched. Only `SEND_DM` exists today —
    not persisted as a column (every automation currently implies exactly
    one action), used by `ActionExecutor` for internal dispatch.
    """

    SEND_DM = "SEND_DM"
