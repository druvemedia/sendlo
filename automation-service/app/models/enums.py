"""Domain enums specific to automation-service."""

from enum import StrEnum


class MatchType(StrEnum):
    """How an automation's `keyword` is compared against incoming comment text.

    `ANY_COMMENT` is the one exception to "compared against `keyword`" — it
    matches every valid incoming comment unconditionally and never inspects
    `keyword`/`comment_text` at all (see `matcher.py::_matches`). `keyword`
    is still populated for an `ANY_COMMENT` automation (a display label,
    defaulting to "Any comment" if the creator doesn't supply one) purely
    because the `keyword`/`normalized_keyword` columns are NOT NULL and back
    two uniqueness indexes — see `automation_service._validate_and_normalize_keyword`.
    """

    EXACT = "EXACT"
    CONTAINS = "CONTAINS"
    STARTS_WITH = "STARTS_WITH"
    ENDS_WITH = "ENDS_WITH"
    REGEX = "REGEX"
    ANY_COMMENT = "ANY_COMMENT"


class MediaScope(StrEnum):
    """Which of a creator's media an automation watches comments on.

    Only `ALL_MEDIA` (today's only behavior) and `SPECIFIC_MEDIA` are
    implemented. `LATEST_MEDIA`/`FUTURE_MEDIA`/`TAGGED_MEDIA` are reserved
    names from the locked architecture, deliberately not added as enum
    values yet — adding them later is a data migration (new enum value),
    not a schema one.
    """

    ALL_MEDIA = "ALL_MEDIA"
    SPECIFIC_MEDIA = "SPECIFIC_MEDIA"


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


class WorkflowStatus(StrEnum):
    """One `workflows` row per published version of an automation's workflow
    (1:many from `automation_id`). Exactly one version per automation_id is
    ever ACTIVE at a time; every prior version is ARCHIVED, not deleted —
    an in-flight `workflow_execution` in instagram-service may still be
    running against an ARCHIVED version's materialized snapshot, so the
    row must never be removed once an execution could reference it.
    """

    ACTIVE = "ACTIVE"
    ARCHIVED = "ARCHIVED"


class MessageTemplateType(StrEnum):
    """What a `MessageTemplate` is meant to be used for — informational/
    filtering only today (nothing yet references `template_id`; that
    wiring is future workflow-engine work), so a template can be reused
    for either purpose in the meantime via `GENERIC`.
    """

    DM = "DM"
    PUBLIC_REPLY = "PUBLIC_REPLY"
    GENERIC = "GENERIC"
