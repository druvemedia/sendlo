"""Domain enums specific to instagram-service. Kept local (not in shared-lib)
because they're business concepts owned by this service, not cross-cutting
infrastructure.
"""

from enum import StrEnum


class AccountType(StrEnum):
    """Mirrors the `account_type` values Meta's Graph API returns for an IG account."""

    BUSINESS = "BUSINESS"
    MEDIA_CREATOR = "MEDIA_CREATOR"
    PERSONAL = "PERSONAL"


class Platform(StrEnum):
    """The social platform a `CreatorMedia` row was synced from. Only
    `INSTAGRAM` exists today — modeled as an enum from day one (rather than
    assumed) so a future platform (TikTok, YouTube, ...) is additive, not a
    schema change. See `app/models/creator_media.py`.
    """

    INSTAGRAM = "INSTAGRAM"


class DeliveryStatus(StrEnum):
    """Mirrors `webhook.events.processing_status` on purpose — same outbox-style
    shape (PENDING -> terminal state, with attempt/backoff bookkeeping on the
    row rather than a separate RETRYING state) proven out in Milestone 5/6.
    """

    PENDING = "PENDING"
    SENT = "SENT"
    FAILED = "FAILED"


class WorkflowExecutionStatus(StrEnum):
    """Shared by both `workflow_executions` and `workflow_execution_steps` —
    an execution row is created already IN_PROGRESS (its step rows are
    created in the same transaction, see `automation_matched_consumer`), so
    it never actually sits PENDING; a step row does, until `workflow_worker`
    picks it up. One enum, not two near-identical ones, since both rows
    share the same underlying state machine.

    `WAITING` (added for `StepType.WAIT_FOR_MESSAGE`): a step/execution
    paused on an external event (an inbound Instagram message), not on
    time or an executor call. Deliberately excluded from
    `WorkflowExecutionRepository.list_due()`'s IN-list — `workflow_worker`'s
    normal poll must never advance a WAITING execution; only
    `workflow_interaction_consumer` (on a matching inbound message) or
    `WorkflowEngine.sweep_expired_waits` (on timeout) may move it out of
    this state.

    `SKIPPED`: a *deliberate* non-execution — a business-policy decision
    (today: "this recipient already has a WAIT_FOR_MESSAGE execution
    waiting"), not something that broke. Deliberately a separate terminal
    state from `FAILED`, discovered as a real gap during live testing: a
    second concurrent trigger for the same recipient was originally
    rejected via the ordinary `FAILED` path, indistinguishable from a real
    Meta/bug failure, and only *after* it had already sent its own first
    DM (the concurrency guard only fired at the WAIT_FOR_MESSAGE step,
    too late to stop that send — see `automation_matched_consumer`'s
    intake-time check, which now stops it before any step runs at all).
    """

    PENDING = "PENDING"
    IN_PROGRESS = "IN_PROGRESS"
    WAITING = "WAITING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
