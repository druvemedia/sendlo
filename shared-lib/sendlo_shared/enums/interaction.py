"""Shared interaction vocabulary. `InteractionType` mirrors `StepType`'s
reasoning: instagram-service both *produces* the value (via each interaction
adapter) and *consumes* it (in `WAIT_FOR_MESSAGE`'s `interaction_types`
config and the workflow builder that authors it), so it lives here rather
than being redeclared per-service.

Verified live: `MESSAGE` (a plain inbound DM) and `POSTBACK` (a button tap)
were each confirmed against a real connected Instagram Login account —
a real `messaging_postbacks` webhook delivery, matching Meta's documented
shape, arrived after tapping a real Button Template button sent via Private
Reply.
"""

from enum import StrEnum


class InteractionType(StrEnum):
    """What kind of inbound signal resumed (or could resume) a
    WAIT_FOR_MESSAGE step. Future values (`STORY_REPLY`, `LIVE_COMMENT`,
    `REACTION`, `MENTION`, ...) are added the same way `StepType` grows —
    a new adapter + enum member, no change to the workflow engine itself,
    which only ever compares this value against a step's own
    `interaction_types` config list.
    """

    MESSAGE = "MESSAGE"
    POSTBACK = "POSTBACK"
