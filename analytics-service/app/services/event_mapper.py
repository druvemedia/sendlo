"""Maps each typed domain event (see `sendlo_shared.event_bus.events`) onto
`raw_events`' generic dimension columns (`workspace_id`, `product_area`,
`channel`, `channel_account_id`, `entity_type`, `entity_id`, `actor_type`,
`actor_id`) plus which producing service (`source`) owns it.

One `elif isinstance(...)` per event class rather than a generic
reflection-based mapper: each event's fields mean something different
(`user_id` vs `sender_id` vs no owner at all), so an explicit mapping is
what keeps a wrong guess from silently mis-attributing a metric — a
`KeyError`-shaped failure here is far preferable to a wrong number in an
admin's revenue dashboard.

Some events (`CommentReceivedEvent`, `InstagramMessageReceivedEvent`,
`InstagramPostbackReceivedEvent`, `WorkflowPublishedEvent`) genuinely do
not carry a `user_id`/workspace owner on the wire today — webhook-service
only resolves the Instagram account, not the Sendlo user who owns it, and
resolving it here would mean a synchronous cross-service call analytics-
service must never make. Their `workspace_id` stays `None`; the same
underlying activity is still fully workspace-attributed via the
downstream events that DO carry `user_id` (`AutomationMatchedEvent`,
`DMSentEvent`, `WorkflowStep*Event`), so no creator-facing metric is lost —
only "raw comments received, unmatched" stays platform-only, not per-creator.
"""

from dataclasses import dataclass

from sendlo_shared.event_bus import (
    AuthSecurityEvent,
    AutomationMatchedEvent,
    BaseEvent,
    CommentReceivedEvent,
    DMSentEvent,
    FollowGateCheckedEvent,
    InstagramAccountConnectedEvent,
    InstagramAccountProfileSnapshotEvent,
    InstagramMessageReceivedEvent,
    InstagramPostbackReceivedEvent,
    InstagramStatusChangedEvent,
    PaymentDisputeCreatedEvent,
    PaymentFailedEvent,
    PaymentRefundedEvent,
    PaymentSucceededEvent,
    SubscriptionActivatedEvent,
    SubscriptionCancelledEvent,
    SubscriptionCreatedEvent,
    SubscriptionExpiredEvent,
    SubscriptionRenewedEvent,
    TrialEndedEvent,
    TrialStartedEvent,
    UserLoggedInEvent,
    UserRegisteredEvent,
    WorkflowCompletedEvent,
    WorkflowPublishedEvent,
    WorkflowStepCompletedEvent,
    WorkflowStepFailedEvent,
    WorkflowStepStartedEvent,
)


@dataclass
class EventDimensions:
    source: str
    actor_type: str = "SYSTEM"
    actor_id: str | None = None
    workspace_id: str | None = None
    product_area: str = "unknown"
    channel: str | None = None
    channel_account_id: str | None = None
    entity_type: str | None = None
    entity_id: str | None = None


_SUBSCRIPTION_LIFECYCLE_ENTITY = "subscription"
_PAYMENT_ENTITY = "payment"


def map_event(event: BaseEvent) -> EventDimensions:  # noqa: C901 - one branch per event type, by design
    if isinstance(event, UserRegisteredEvent):
        return EventDimensions(
            source="auth-service", actor_type="USER", actor_id=event.user_id, workspace_id=event.user_id,
            product_area="auth", entity_type="user", entity_id=event.user_id,
        )
    if isinstance(event, UserLoggedInEvent):
        return EventDimensions(
            source="auth-service", actor_type="USER", actor_id=event.user_id, workspace_id=event.user_id,
            product_area="auth", entity_type="session", entity_id=event.session_id,
        )
    if isinstance(event, AuthSecurityEvent):
        return EventDimensions(
            source="auth-service", actor_type="USER", actor_id=event.user_id, workspace_id=event.user_id,
            product_area="auth", entity_type="user", entity_id=event.user_id,
        )
    if isinstance(event, InstagramAccountConnectedEvent):
        return EventDimensions(
            source="instagram-service", actor_type="USER", actor_id=event.user_id, workspace_id=event.user_id,
            product_area="instagram", channel="instagram", channel_account_id=event.instagram_account_id,
            entity_type="instagram_account", entity_id=event.instagram_account_id,
        )
    if isinstance(event, InstagramAccountProfileSnapshotEvent):
        return EventDimensions(
            source="instagram-service", actor_type="SYSTEM", workspace_id=event.user_id,
            product_area="instagram", channel="instagram", channel_account_id=event.instagram_account_id,
            entity_type="instagram_account", entity_id=event.instagram_account_id,
        )
    if isinstance(event, InstagramStatusChangedEvent):
        return EventDimensions(
            source="instagram-service", actor_type="USER", actor_id=event.user_id, workspace_id=event.user_id,
            product_area="instagram", channel="instagram", entity_type="instagram_account", entity_id=event.user_id,
        )
    if isinstance(event, CommentReceivedEvent):
        return EventDimensions(
            source="webhook-service", actor_type="SYSTEM", product_area="instagram", channel="instagram",
            channel_account_id=event.instagram_account_id, entity_type="comment", entity_id=event.comment_id,
        )
    if isinstance(event, AutomationMatchedEvent):
        return EventDimensions(
            source="automation-service", actor_type="SYSTEM", workspace_id=event.user_id,
            product_area="automation", channel="instagram", channel_account_id=event.instagram_account_id,
            entity_type="automation", entity_id=event.automation_id,
        )
    if isinstance(event, WorkflowPublishedEvent):
        return EventDimensions(
            source="automation-service", actor_type="SYSTEM", product_area="automation",
            entity_type="workflow", entity_id=event.workflow_id,
        )
    if isinstance(event, DMSentEvent):
        return EventDimensions(
            source="instagram-service", actor_type="SYSTEM", workspace_id=event.user_id,
            product_area="messaging", channel="instagram", channel_account_id=event.instagram_account_id,
            entity_type="automation", entity_id=event.automation_id,
        )
    if isinstance(event, (WorkflowStepStartedEvent, WorkflowStepCompletedEvent, WorkflowStepFailedEvent)):
        return EventDimensions(
            source="instagram-service", actor_type="SYSTEM", workspace_id=event.user_id,
            product_area="automation", channel="instagram",
            entity_type="automation", entity_id=event.automation_id,
        )
    if isinstance(event, WorkflowCompletedEvent):
        return EventDimensions(
            source="instagram-service", actor_type="SYSTEM", workspace_id=event.user_id,
            product_area="automation", channel="instagram",
            entity_type="automation", entity_id=event.automation_id,
        )
    if isinstance(event, FollowGateCheckedEvent):
        # Follow to Get Link: the funnel source (comments -> content
        # requests -> follow checks -> verified -> delivered) — same
        # dimension shape as the other workflow-step events above, keyed
        # on automation_id so per-automation follow-gate conversion can be
        # queried the same way any other automation metric already is.
        return EventDimensions(
            source="instagram-service", actor_type="SYSTEM", workspace_id=event.user_id,
            product_area="automation", channel="instagram", channel_account_id=event.instagram_account_id,
            entity_type="automation", entity_id=event.automation_id,
        )
    if isinstance(event, InstagramMessageReceivedEvent):
        return EventDimensions(
            source="webhook-service", actor_type="SYSTEM", product_area="messaging", channel="instagram",
            channel_account_id=event.instagram_account_id, entity_type="message", entity_id=event.message_id,
        )
    if isinstance(event, InstagramPostbackReceivedEvent):
        return EventDimensions(
            source="webhook-service", actor_type="SYSTEM", product_area="messaging", channel="instagram",
            channel_account_id=event.instagram_account_id, entity_type="postback", entity_id=event.mid,
        )
    if isinstance(event, (PaymentSucceededEvent, PaymentFailedEvent, PaymentRefundedEvent, PaymentDisputeCreatedEvent)):
        return EventDimensions(
            source="payment-service", actor_type="USER", actor_id=event.user_id, workspace_id=event.user_id,
            product_area="billing", entity_type=_PAYMENT_ENTITY, entity_id=getattr(event, "payment_id", None),
        )
    if isinstance(
        event,
        (SubscriptionCreatedEvent, SubscriptionActivatedEvent, SubscriptionRenewedEvent,
         SubscriptionCancelledEvent, SubscriptionExpiredEvent),
    ):
        return EventDimensions(
            source="payment-service", actor_type="USER", actor_id=event.user_id, workspace_id=event.user_id,
            product_area="billing", entity_type=_SUBSCRIPTION_LIFECYCLE_ENTITY, entity_id=event.subscription_id,
        )
    if isinstance(event, (TrialStartedEvent, TrialEndedEvent)):
        return EventDimensions(
            source="payment-service", actor_type="USER", actor_id=event.user_id, workspace_id=event.user_id,
            product_area="billing", entity_type=_SUBSCRIPTION_LIFECYCLE_ENTITY, entity_id=event.subscription_id,
        )

    # Unmapped event type reaching here would be a routing-key/consumer
    # mismatch (a queue bound to a routing key this mapper doesn't know
    # about) — fail loudly rather than silently store an unattributed row.
    raise ValueError(f"No dimension mapping defined for event type {type(event).__name__}")


# Event names this service actually subscribes to — the single list used by
# both `app/workers/event_consumer_worker.py` (RabbitMQ binding) and tests
# (to assert every bound routing key has a mapper branch above).
SUBSCRIBED_EVENT_NAMES: list[str] = [
    "user.registered",
    "user.logged_in",
    "auth.security_event",
    "instagram_account.connected",
    "instagram_account.profile_snapshot",
    "instagram_status.changed",
    "comment.received",
    "automation.matched",
    "workflow.published",
    "dm.sent",
    "workflow_step.started",
    "workflow_step.completed",
    "workflow_step.failed",
    "workflow.completed",
    "follow_gate.checked",
    "instagram_message.received",
    "instagram_postback.received",
    "payment.succeeded",
    "payment.failed",
    "payment.refunded",
    "payment.dispute_created",
    "subscription.created",
    "subscription.activated",
    "subscription.renewed",
    "subscription.cancelled",
    "subscription.expired",
    "trial.started",
    "trial.ended",
]

# Which of the above count as "this workspace did something today" for
# DAU/WAU/MAU (Analytics Platform, Phase 1 review point #1) — deliberately
# NOT every event: a passive inbound webhook or a definition-only workflow
# publish isn't evidence a creator was actively using Sendlo. `activity_type`
# is this same event_name, kept as its own dimension so a future query can
# break DAU down by activity kind without a schema change.
QUALIFYING_ACTIVITY_EVENT_NAMES: set[str] = {
    "user.logged_in",
    "dm.sent",
    "automation.matched",
    "workflow.completed",
}
