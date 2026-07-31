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
    """`SEND_DM`, `PUBLIC_REPLY`, `HIDE_COMMENT`, and `WAIT_FOR_MESSAGE` are
    implemented. `FOLLOW_REQUEST` deliberately does NOT exist here —
    verified against Meta's own IG User field/edge reference that no follow
    action, follow-verification, or followers/following list exists anywhere
    in the Instagram Graph API, so there is no real capability to back it.

    `WAIT_FOR_MESSAGE` is verified live (not just from docs): a real
    connected Instagram Login account was subscribed to the `messages`
    webhook field and delivered real inbound-DM webhooks
    (`entry[].messaging[]`, containing `sender.id`/`message.mid`/
    `message.text`) — confirming instagram-service can actually observe a
    fan's reply. It is deliberately NOT dispatched through the
    `StepExecutor` registry: it performs no Meta action of its own (nothing
    to send/reply/hide), it only pauses an execution until a matching
    inbound message arrives or a timeout elapses — an engine-owned concept,
    same category as a time-based WAIT, not an executor concern. See
    `executor_registry.ENGINE_HANDLED_STEP_TYPES`.

    Future values (`DELETE_COMMENT`, ...) are added later as new enum
    members — a data migration (`ALTER TYPE ... ADD VALUE`), not a schema
    one — exactly as `MatchType` grew STARTS_WITH/ENDS_WITH/REGEX after its
    initial release.
    """

    SEND_DM = "SEND_DM"
    PUBLIC_REPLY = "PUBLIC_REPLY"
    HIDE_COMMENT = "HIDE_COMMENT"
    WAIT_FOR_MESSAGE = "WAIT_FOR_MESSAGE"
