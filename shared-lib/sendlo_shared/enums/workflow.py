"""Shared workflow vocabulary. `StepType` is defined once here (not
duplicated per-service) because automation-service *produces* step type
values (in `workflow_steps.step_type`) that instagram-service must
*interpret* identically (in `workflow_execution_steps.step_type` and the
`StepExecutor` registry) — unlike a purely internal enum such as
automation-service's own `MatchType`, drift between the two sides here
would silently break execution.
"""

from enum import StrEnum


class StepType(StrEnum):
    """`SEND_DM`, `PUBLIC_REPLY`, `HIDE_COMMENT`, `WAIT_FOR_MESSAGE`, and
    `FOLLOW_GATE` are implemented.

    An earlier version of this docstring claimed no follow-verification
    capability exists anywhere in the Instagram Graph API. That was wrong —
    corrected after a real API-doc check (not just a web search, which
    under-indexes deep API reference pages): Meta's Instagram User Profile
    API (`GET /{IGSID}?fields=is_user_follow_business`, Instagram Login
    scopes `instagram_business_basic`+`instagram_business_manage_messages`)
    does report follow status — but only once Meta's own "user consent"
    precondition is met (the user has messaged the business, or clicked an
    icebreaker/persistent-menu/button interaction — a bare comment does
    not establish it). Whether Sendlo's own Private-Reply-then-button-tap
    interaction satisfies that precondition is NOT confirmed by
    documentation and needs empirical validation against a real Meta test
    account — see `sendlo_shared.enums.follow_gate` and
    `instagram-service/app/services/follow_verification.py`'s module
    docstrings for the full reasoning and how an unresolved/ambiguous Meta
    response is handled (never fabricated into FOLLOWING or NOT_FOLLOWING).

    `FOLLOW_GATE` is engine-handled, like `WAIT_FOR_MESSAGE` — it performs a
    real Meta call (unlike `WAIT_FOR_MESSAGE`) but shares the same
    "pause an execution until an external event or timeout" shape, which is
    why it isn't dispatched through the `StepExecutor` registry either. See
    `executor_registry.ENGINE_HANDLED_STEP_TYPES`.

    `WAIT_FOR_MESSAGE` is verified live (not just from docs): a real
    connected Instagram Login account was subscribed to the `messages`
    webhook field and delivered real inbound-DM webhooks
    (`entry[].messaging[]`, containing `sender.id`/`message.mid`/
    `message.text`) — confirming instagram-service can actually observe a
    fan's reply. It is deliberately NOT dispatched through the
    `StepExecutor` registry: it performs no Meta action of its own (nothing
    to send/reply/hide), it only pauses an execution until a matching
    inbound message arrives or a timeout elapses — an engine-owned concept,
    same category as a time-based WAIT, not an executor concern.

    Future values (`DELETE_COMMENT`, ...) are added later as new enum
    members — a data migration (`ALTER TYPE ... ADD VALUE`), not a schema
    one — exactly as `MatchType` grew STARTS_WITH/ENDS_WITH/REGEX after its
    initial release.
    """

    SEND_DM = "SEND_DM"
    PUBLIC_REPLY = "PUBLIC_REPLY"
    HIDE_COMMENT = "HIDE_COMMENT"
    WAIT_FOR_MESSAGE = "WAIT_FOR_MESSAGE"
    FOLLOW_GATE = "FOLLOW_GATE"
