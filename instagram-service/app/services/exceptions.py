"""Internal signaling exceptions for calls to Meta. Not HTTP-facing (unlike
`sendlo_shared.exceptions`) — these only ever propagate between
`MetaCallGuard`/`DeliveryManager` and their callers (`attempt_delivery` for
the legacy `MessageDelivery` path, `SendDMExecutor`/`PublicReplyExecutor`
for the workflow path), never out through an API response.
"""


class DeliveryIneligible(Exception):
    """Outside Meta's messaging window — will never succeed; no point
    retrying. DM-specific (Meta's Private Reply window); public replies
    have no equivalent restriction, so `PublicReplyExecutor` never raises this.
    """


class AccountUnavailable(Exception):
    """The Instagram account is missing or disconnected — won't succeed
    without the creator reconnecting; not something backoff fixes."""


class MetaRateLimited(Exception):
    """Meta API rate limit reached — transient, worth retrying later.
    Shared by every kind of Meta call (`MetaCallGuard`), not DM-specific.
    """


class StepConfigError(ValueError):
    """A workflow step is configured in a way that can't be executed. A class
    of its own so that its text, written for the creator, is kept as the
    step's error (`stored_error_text` drops the text of a plain `ValueError`)."""


class WorkflowVersionNotReplicated(Exception):
    """`workflow_definition_consumer` hasn't (yet) materialized the
    `WorkflowVersion` an `AutomationMatchedEvent` refers to — raised by
    `automation_matched_consumer` so the message is nacked and redelivered
    (the existing `EventConsumer`/DLQ machinery already handles this; no new
    retry mechanism needed). In practice this window should be tiny — a
    workflow must be published before any automation using it can ever
    match a comment — but RabbitMQ gives no cross-queue ordering guarantee,
    so this is a real, if rare, possibility, not just defensive code.
    """


class AccountRestrictedForDeletion(AccountUnavailable):
    """Sendlo V1.1 §5.7: the account owner has an open account-deletion
    request. Subclasses `AccountUnavailable`, so every existing caller gives
    the action up (no Meta call is made) exactly as for a disconnected
    account."""


class RestrictionStateUnknown(MetaRateLimited):
    """Sendlo V1.1 §5.7: whether the owner is restricted cannot be
    established right now (fail closed). Subclasses `MetaRateLimited`, so
    every existing caller DEFERS the action with its normal retry/backoff
    and no Meta call is made."""
