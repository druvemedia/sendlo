"""Typed domain events published/consumed over RabbitMQ via `sendlo_shared.event_bus`.

Modeling the comment-to-DM flow as a chain of named events (rather than an
implicit "webhook receives comment -> send DM" call chain) makes each step
independently auditable and lets us add subscribers later (analytics,
retries) without touching the producer.

    CommentReceivedEvent -> AutomationMatchedEvent -> DMSentEvent

There's deliberately no intermediate "DMScheduled"/"DeliveryRequested" event
between the last two: with exactly one delivery channel (Instagram DM) and
no other channel imminent, `AutomationMatchedEvent` already *is* the
delivery trigger — inserting a generic multi-channel event now would be
routing infrastructure for channels that don't exist yet. (Milestone 1
originally sketched a `DMScheduledEvent` here; removed once the real design
solidified in Milestone 8, since it was never published by anything.)

`LinkClickedEvent` is reserved for a future click-tracking feature on the
`url` an automation sends (not yet built).

Only the event *shapes* are defined here in Milestone 1; producers/consumers
are wired in as each milestone builds the service that owns them
(webhook-service publishes `CommentReceivedEvent` in Milestone 6,
automation-service publishes `AutomationMatchedEvent` in Milestone 7,
instagram-service's result feeds `DMSentEvent` in Milestone 8).
"""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from sendlo_shared.cache import WatermarkConfig
from sendlo_shared.utils import utcnow


class BaseEvent(BaseModel):
    """Common envelope fields every domain event carries.

    `event_name` is a real (not class-only) field so it round-trips through
    JSON and `EventConsumer` can use it to pick the right subclass to
    deserialize into.

    `event_id` is what consumer idempotency keys off of (`EventConsumer`
    checks/sets `processed:{event_id}` in Redis before invoking a handler) —
    unlike `payload_fingerprint` on webhook-service's outbox table, this
    identifies one occurrence of a *published* event, not one raw webhook
    delivery, so it stays meaningful even for events with no natural
    upstream fingerprint (e.g. `UserLoggedInEvent`).
    """

    event_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    event_name: str
    event_version: int = 1
    correlation_id: str | None = None
    occurred_at: datetime = Field(default_factory=utcnow)


class InstagramAccountConnectedEvent(BaseEvent):
    """Published by instagram-service once OAuth completes and the account is stored."""

    event_name: Literal["instagram_account.connected"] = "instagram_account.connected"

    user_id: str
    instagram_account_id: str
    instagram_user_id: str
    username: str | None = None


class CommentReceivedEvent(BaseEvent):
    """Published by webhook-service when Meta notifies us of a new comment."""

    event_name: Literal["comment.received"] = "comment.received"

    instagram_account_id: str
    media_id: str
    comment_id: str
    commenter_instagram_id: str
    comment_text: str
    # Optional: Meta doesn't always include a username on the comment's
    # `from` object. Added in Milestone 7 so automation-service's message
    # templates can render `{{username}}` — the outbox worker back-fills it
    # from the raw payload it already stores, no schema change needed on
    # webhook-service's side.
    commenter_username: str | None = None


class AutomationMatchedEvent(BaseEvent):
    """Published by automation-service when a comment matches an automation's keyword."""

    event_name: Literal["automation.matched"] = "automation.matched"

    automation_id: str
    user_id: str
    instagram_account_id: str
    comment_id: str
    recipient_id: str
    matched_keyword: str
    message: str
    link: str | None = None
    dry_run: bool = False
    # The *original* CommentReceivedEvent's `occurred_at` (not this event's
    # own) — Milestone 8's `EligibilityChecker` needs to know how long ago
    # the triggering comment happened relative to Meta's messaging window,
    # not how long ago automation-service finished matching it.
    comment_created_at: datetime
    # Additive (Workflow Engine Phase A): a lightweight reference, never the
    # full step list — instagram-service materializes the actual steps from
    # its own `workflow_versions` replica (populated by `WorkflowPublishedEvent`),
    # keyed by these two fields, not by embedding them here. Both None for
    # every automation that has no workflow attached yet (the legacy path,
    # unchanged) — see `Automation.workflow_id`'s docstring.
    workflow_id: str | None = None
    workflow_version: int | None = None
    # Additive (Workflow Engine Phase A, Milestone M1.5): the raw per-match
    # data a workflow-side VariableResolver needs to render `{{username}}`/
    # `{{comment}}` at send time — the legacy path already has this
    # (rendered into `message` above at automation-service, using
    # `CommentReceivedEvent` directly); the workflow path can't re-derive it
    # later since instagram-service never queries automation-service after
    # execution starts, so it has to ride along on this event instead.
    commenter_username: str | None = None
    comment_text: str | None = None


class InstagramMessageReceivedEvent(BaseEvent):
    """Published by webhook-service when Meta delivers an inbound Instagram
    DM. Structurally a separate pipeline from `CommentReceivedEvent`: Meta's
    messaging webhook payload (`entry[].messaging[]`) is a different shape
    from the comment payload (`entry[].changes[]`), confirmed via a live
    webhook delivery to a real connected account — not merged into
    `CommentReceivedEvent`.

    `instagram_account_id` is the resolved Sendlo account (the one Meta
    delivered the DM *to*, i.e. `entry[].id`/`recipient.id`), not the sender.
    """

    event_name: Literal["instagram_message.received"] = "instagram_message.received"

    instagram_account_id: str
    sender_id: str
    message_id: str
    text: str


class InstagramPostbackReceivedEvent(BaseEvent):
    """Published by webhook-service when Meta delivers a button tap
    (`messaging_postbacks` webhook field) — structurally a sibling of
    `InstagramMessageReceivedEvent`'s payload shape (`entry[].messaging[]`),
    but with a `postback` key instead of `message`, so it's parsed and
    published as its own event rather than folded into the message one.
    Confirmed live: a real Button Template button tap delivered exactly
    this shape (`sender.id`, `recipient.id`, `postback.title`,
    `postback.payload`, `postback.mid`).
    """

    event_name: Literal["instagram_postback.received"] = "instagram_postback.received"

    instagram_account_id: str
    sender_id: str
    payload: str
    title: str
    mid: str


class WhatsAppMessageReceivedEvent(BaseEvent):
    """Published by webhook-service's outbox worker when Meta delivers an
    inbound WhatsApp message. See `WhatsAppMessageStatusEvent` below for the
    delivery/read-status counterpart (Phase 1C).

    `whatsapp_account_id` is the resolved Sendlo account (the one Meta
    delivered the message *to*, via `value.metadata.phone_number_id`) —
    resolved once by the outbox worker via the Redis account-resolution
    cache, never a webhook-supplied user id, same posture as
    `InstagramMessageReceivedEvent.instagram_account_id`.

    `message_timestamp` is Meta's own timestamp for when the message was
    sent, distinct from `BaseEvent.occurred_at` (when this event was
    published).

    `contact_user_id` is Meta's business-scoped id of the customer (WA5-1a). `contact_wa_id`, the phone number, is
    None when Meta does not share it. Events published before WA5-1a have no user id and may have an empty number.
    """

    event_name: Literal["whatsapp_message.received"] = "whatsapp_message.received"

    whatsapp_account_id: str
    contact_wa_id: str | None = None
    contact_name: str | None = None
    contact_user_id: str | None = None
    contact_username: str | None = None
    wa_message_id: str
    message_type: str
    text_body: str | None = None
    message_timestamp: datetime


class WhatsAppMessageStatusEvent(BaseEvent):
    """Published by webhook-service's outbox worker when Meta delivers a
    delivery/read/failure status for a message *we* sent (Phase 1C).
    Structurally a sibling of `WhatsAppMessageReceivedEvent` — same
    resolution posture (`whatsapp_account_id` pre-resolved by the outbox
    worker, never trusted from raw webhook data) — but a distinct event
    name/queue routing key since it updates an existing message rather
    than creating one.

    `wa_message_id` is the correlation key back to the `ConversationMessage`
    row this status applies to. A status that arrives before its message is
    stored in `whatsapp_unmatched_statuses` and applied when the message row
    is created. `status` is one of Meta's own values (`sent`,
    `delivered`, `read`, `failed`); the consumer applies its own
    monotonic-progression rule (never let an older status overwrite a
    newer one) — that rule lives at the persistence layer, not here.
    """

    event_name: Literal["whatsapp_message.status_updated"] = "whatsapp_message.status_updated"

    whatsapp_account_id: str
    wa_message_id: str
    status: str
    status_timestamp: datetime
    failed_reason: str | None = None


class DMSentEvent(BaseEvent):
    """Published by instagram-service once it's finished attempting the DM
    (either Meta confirmed it, or delivery was given up on) — `success`
    distinguishes the two, `error_message` is populated for the latter.
    """

    event_name: Literal["dm.sent"] = "dm.sent"

    automation_id: str
    user_id: str
    instagram_account_id: str
    recipient_id: str
    delivery_id: str
    meta_message_id: str | None = None
    success: bool = True
    error_message: str | None = None


class PublicReplySentEvent(BaseEvent):
    """Published by instagram-service once it's finished attempting a public
    comment reply — mirrors `DMSentEvent`'s shape/semantics exactly
    (`success` distinguishes a confirmed Meta 2xx from a failed attempt),
    added in Usage & Limits Tracking Phase 1 to close two gaps the audit
    found together: public replies had no domain event at all, so they were
    invisible to both analytics (`aggregation_worker.py` only special-cases
    `step_type == "SEND_DM"`) and to usage metering (`monthly_comments` has
    no data source without this). `PublicReplyExecutor` has no
    `MessageDelivery`-style retry/delivery-record bookkeeping today and this
    event doesn't add any — it's a direct one-shot outcome signal, same as
    the executor's own send call.
    """

    event_name: Literal["public_reply.sent"] = "public_reply.sent"

    automation_id: str
    user_id: str
    instagram_account_id: str
    comment_id: str
    reply_comment_id: str | None = None
    success: bool = True
    error_message: str | None = None


class LinkClickedEvent(BaseEvent):
    """Reserved for a future click-tracking feature on links sent via DM. Not yet produced."""

    event_name: Literal["link.clicked"] = "link.clicked"

    automation_id: str
    recipient_instagram_id: str
    url: str


class WorkflowStepSnapshot(BaseModel):
    """One step within `WorkflowPublishedEvent.steps` — the compiled shape
    of an automation-service `WorkflowStep` row at publish time. Not a
    `BaseEvent` itself (no envelope fields); only ever appears nested.
    """

    step_order: int
    step_type: str
    is_active: bool = True
    config: dict = Field(default_factory=dict)
    condition: dict | None = None


class WorkflowPublishedEvent(BaseEvent):
    """Published by automation-service exactly once per workflow edit (not
    per comment match — see `AutomationMatchedEvent.workflow_id`'s
    docstring for why the two are deliberately kept separate). Carries the
    full compiled step list because this fires rarely; instagram-service
    consumes it into its own durable `workflow_versions` replica and never
    queries automation-service for it again.
    """

    event_name: Literal["workflow.published"] = "workflow.published"

    automation_id: str
    workflow_id: str
    version: int
    steps: list[WorkflowStepSnapshot]
    # sha256 of the canonicalized (automation_id, version, steps) payload —
    # lets the replication consumer detect a replayed/duplicate delivery
    # cheaply and skip re-storing identical data.
    content_hash: str


class WorkflowStepStartedEvent(BaseEvent):
    """Published by instagram-service's workflow engine when a step is
    picked up for execution. Purely observational — the engine's own
    `workflow_execution_steps` row is the source of truth; this is what
    lets an analytics/audit subscriber react without polling that table.
    """

    event_name: Literal["workflow_step.started"] = "workflow_step.started"

    workflow_execution_id: str
    automation_id: str
    user_id: str
    workflow_id: str
    workflow_version: int
    step_order: int
    step_type: str


class WorkflowStepCompletedEvent(BaseEvent):
    """Published when a step's `StepExecutor.execute()` succeeds."""

    event_name: Literal["workflow_step.completed"] = "workflow_step.completed"

    workflow_execution_id: str
    automation_id: str
    user_id: str
    workflow_id: str
    workflow_version: int
    step_order: int
    step_type: str
    duration_ms: int | None = None


class WorkflowStepFailedEvent(BaseEvent):
    """Published on a step attempt failure — `will_retry` distinguishes a
    scheduled retry from giving up permanently (mirrors `DMSentEvent`'s
    `success`/`error_message` split, one level more granular).
    """

    event_name: Literal["workflow_step.failed"] = "workflow_step.failed"

    workflow_execution_id: str
    automation_id: str
    user_id: str
    workflow_id: str
    workflow_version: int
    step_order: int
    step_type: str
    error_message: str
    attempts: int
    will_retry: bool


class WorkflowCompletedEvent(BaseEvent):
    """Published once a `WorkflowExecution` reaches a terminal state —
    every step succeeded (`COMPLETED`), one failed permanently (`FAILED`),
    or a step was deliberately skipped as a business-policy decision
    (`SKIPPED` — e.g. a WAIT_FOR_MESSAGE conflict with an already-waiting
    execution for the same recipient), never sent by the WorkflowEngine
    itself for `SKIPPED` (the intake-time skip in
    `automation_matched_consumer` never reaches the engine at all).
    """

    event_name: Literal["workflow.completed"] = "workflow.completed"

    workflow_execution_id: str
    automation_id: str
    user_id: str
    workflow_id: str
    workflow_version: int
    status: Literal["COMPLETED", "FAILED", "SKIPPED"]
    completed_at: datetime


class FollowGateCheckedEvent(BaseEvent):
    """Published by `WorkflowEngine.resume_follow_gate` on every follow-gate
    verification attempt (Follow to Get Link feature) — one event per tap
    of "I'm Following", not just on the final outcome, so the funnel
    (comments -> content requests -> follow checks -> verified -> delivered)
    and the `follow_verification_consent_required` rate specifically (the
    signal this feature's staged rollout depends on — see
    `instagram-service/app/services/follow_verification.py`'s module
    docstring) are both fully observable from this one event stream.
    """

    event_name: Literal["follow_gate.checked"] = "follow_gate.checked"

    workflow_execution_id: str
    automation_id: str
    user_id: str
    instagram_account_id: str
    recipient_id: str
    step_order: int
    attempt: int
    status: Literal["FOLLOWING", "NOT_FOLLOWING", "CONSENT_REQUIRED", "RATE_LIMITED", "TEMPORARY_ERROR", "UNKNOWN"]


class UserRegisteredEvent(BaseEvent):
    """Published by auth-service right after a new account is created.

    Not consumed by anything yet — the point is that analytics/onboarding-
    email/notification features can subscribe later without auth-service
    changing at all.
    """

    event_name: Literal["user.registered"] = "user.registered"

    user_id: str
    # None for an account created from a verified mobile number, which adds
    # its email after signing in (docs/auth/UNIFIED_AUTH.md).
    email: str | None = None
    # None for an account created with Google or Apple.
    phone: str | None = None


class UserLoggedInEvent(BaseEvent):
    """Published by auth-service on every successful login."""

    event_name: Literal["user.logged_in"] = "user.logged_in"

    user_id: str
    session_id: str
    ip_address: str | None = None
    # Milestone 9: which credential this session was actually issued from
    # ("PHONE_OTP" / "GOOGLE" / "APPLE"; "EMAIL_PASSWORD" / "PHONE_PASSWORD"
    # only in events from before OTP-only sign-in) — lets analytics compare
    # sign-in methods without joining back to `auth.sessions`.
    auth_method: str | None = None


class AuthSecurityEvent(BaseEvent):
    """Published by auth-service alongside every security-notification email
    (password/email/phone change, Google link/unlink, mass session revoke,
    a failed login). Nothing consumes this yet — same "define the shape now,
    let analytics/an admin audit dashboard subscribe later" reasoning as
    every other event here — but a raw `LoginAttempt` row already records
    failed logins durably; this event is what lets a future subscriber react
    in real time instead of polling that table.
    """

    event_name: Literal["auth.security_event"] = "auth.security_event"

    user_id: str
    action: Literal[
        # No longer published (OTP-only sign-in); kept so stored events still parse.
        "PASSWORD_CHANGED",
        "EMAIL_CHANGED",
        "PHONE_CHANGED",
        "GOOGLE_LINKED",
        "GOOGLE_UNLINKED",
        "SESSIONS_REVOKED",
        "LOGIN_FAILED",
    ]
    ip_address: str | None = None
    # M-A Phase 2 (optional, additive). `action` stays a fixed list: a new value would be rejected by
    # every consumer built before it and dead-lettered, so single-session revocation is its own event
    # (`AuthSessionRevokedEvent`). Both fields are absent from events published before Phase 2 and while
    # auth-service's SESSION_REVOCATION_EVENTS_ENABLED is off; consumers then behave as before (every
    # SESSIONS_REVOKED / PHONE_CHANGED signs out every device).
    # The session that survived the action (a phone change keeps the session that made it).
    kept_session_id: str | None = None
    # Whether the action revoked any session. False only for PHONE_CHANGED when a first number was added
    # (nothing is revoked). None: not stated (older publisher), read as True.
    sessions_revoked: bool | None = None


class AuthSessionRevokedEvent(BaseEvent):
    """M-A Phase 2: auth-service ended sign-in sessions WITHOUT publishing an
    `AuthSecurityEvent`, so no security notice is sent for it: one session
    (`session_id`: logout, refresh-token reuse) or every session of the user
    (`all_sessions`: admin suspension or deletion, a deletion request, an
    unfinished sign-up whose number was claimed by another account).

    Published after the revocation is committed, best effort, and only while
    auth-service's `SESSION_REVOCATION_EVENTS_ENABLED` is on. A new event name
    rather than a new `AuthSecurityEvent.action`: consumers built before it
    are not bound to its routing key and never receive it.

    `reason` is descriptive only (`LOGOUT`, `REFRESH_REUSE`,
    `SIGN_UP_RELEASED`, `ACCOUNT_SUSPENDED`, `ACCOUNT_DELETED`,
    `DELETION_REQUESTED`, `DELETION_LOCKED`, `HARD_DELETED`); it is a plain
    string so a new reason never makes an older consumer reject the event.
    Ids only, never contact details.
    """

    event_name: Literal["auth.session_revoked"] = "auth.session_revoked"

    user_id: str
    session_id: str | None = None
    all_sessions: bool = False
    reason: str

    @model_validator(mode="after")
    def _one_scope(self) -> "AuthSessionRevokedEvent":
        if self.all_sessions == (self.session_id is not None):
            raise ValueError("exactly one of session_id or all_sessions")
        return self


class CapabilityChangedEvent(BaseEvent):
    """Published by auth-service whenever any fact `CapabilityService` cares
    about changes (registration completing, login, password/Google link or
    unlink, email/phone re-verification). Represents *current* state, not a
    delta — republishing it for the same user is a safe, idempotent
    overwrite, which is exactly what a Redis-cache rebuild-by-replay needs
    (see Milestone 10: `app/workers/rebuild_capability_cache.py`).
    """

    event_name: Literal["capability.changed"] = "capability.changed"

    user_id: str
    email_verified: bool
    phone_verified: bool
    has_credential: bool


class InstagramAccountProfileSnapshotEvent(BaseEvent):
    """Published by instagram-service's `profile_refresh_worker` on every
    successful refresh cycle (Analytics Platform, Phase 2) — instagram-service
    itself only ever stores the *current* `followers_count`/`media_count`
    (overwritten in place each refresh, see `InstagramAccount`); this event
    is what lets a consumer build a point-in-time history without
    instagram-service needing a new table of its own. Not published on a
    failed refresh (the existing `followers_count`/`media_count` haven't
    actually changed, so there's nothing new to snapshot).
    """

    event_name: Literal["instagram_account.profile_snapshot"] = "instagram_account.profile_snapshot"

    user_id: str
    instagram_account_id: str
    followers_count: int | None = None
    media_count: int | None = None


class InstagramStatusChangedEvent(BaseEvent):
    """Published by instagram-service on connect/disconnect. Same
    current-state-not-delta reasoning as `CapabilityChangedEvent` — a rebuild
    job replays this for every account to repopulate a lost cache.
    """

    event_name: Literal["instagram_status.changed"] = "instagram_status.changed"

    user_id: str
    connected: bool
    token_expired: bool
    # Unified Notifications Phase 1 (additive, optional): which account and why this was published.
    # `reason` is one of INSTAGRAM_STATUS_REASONS below. It is a plain string, not a Literal, so a
    # consumer built with an older shared-lib never rejects a reason added later. None = published
    # by an image from before Phase 1; consumers must treat it as "cause unknown".
    instagram_account_id: str | None = None
    username: str | None = None
    reason: str | None = None


# `InstagramStatusChangedEvent.reason` values. `rebuild` is the operational replay
# (`rebuild_instagram_status`): current state, not a change, so it must never notify anyone.
INSTAGRAM_STATUS_REASONS = frozenset(
    {"oauth_connected", "user_disconnected", "token_refresh_failed", "token_refreshed", "rebuild"}
)


class GmbReviewDiscoveredEvent(BaseEvent):
    """Published by gmb-service's review-sync-worker when a Google Business
    Profile review is newly discovered OR its Google `updateTime` changed
    since the last sync — one event name covers both cases (see
    `review_sync_service.py`'s module docstring for why a separate
    "updated" event isn't warranted), distinguished by `is_new`.

    Deliberately carries only identifiers, never review text/reviewer
    name/rating: Google's Business Profile API content policy caps how
    long API-sourced Content may be stored, and this event's queue has no
    consumer until a later phase — anything richer placed here would sit
    in an unconsumed durable queue for an unbounded time with no retention
    mechanism of its own. Consumers re-read the current (retention-aware)
    row from gmb-service's own database instead.
    """

    event_name: Literal["gmb.review.discovered"] = "gmb.review.discovered"

    user_id: str
    gmb_account_id: str
    gmb_location_id: str
    gmb_review_id: str
    google_review_id: str
    google_review_resource: str
    is_new: bool
    # Unified Notifications Phase 1 (additive, optional; still no review text, reviewer or rating):
    # `initial_sync` is True while the location has never completed a sync, i.e. this review is part
    # of the first backfill, not something that just arrived. `google_create_time` is when Google
    # says the review was written. None = published by an image from before Phase 1.
    initial_sync: bool | None = None
    google_create_time: datetime | None = None


class GmbStatusChangedEvent(BaseEvent):
    """Published by gmb-service when a connected Google account's usable
    state changes — today, only on a review-sync token-refresh failure
    (see `review_sync_service.py`). Same current-state-not-delta shape as
    `InstagramStatusChangedEvent`.
    """

    event_name: Literal["gmb.status.changed"] = "gmb.status.changed"

    user_id: str
    gmb_account_id: str
    connected: bool
    token_expired: bool


class GmbReplyPublishedEvent(BaseEvent):
    """Unified Notifications Phase 1. Published (through gmb-service's transactional outbox,
    `gmb.gmb_event_outbox`) when a reply to a Google review is confirmed published on Google:
    the same transaction that marks the reply attempt PUBLISHED. `origin` is the attempt's own
    origin (`OWNER` = the owner pressed publish, `AUTOMATION` = Sendlo's auto-reply). `user_id`
    is the owner of the location's Google account at publish time. Carries identifiers only:
    never the reply or review text."""

    event_name: Literal["gmb.reply.published"] = "gmb.reply.published"

    user_id: str
    gmb_account_id: str
    gmb_location_id: str
    gmb_review_id: str
    reply_attempt_id: str
    origin: str


class GmbPostPublishedEvent(BaseEvent):
    """Unified Notifications Phase 1. Published through gmb-service's outbox when a SCHEDULED
    Google post reaches its terminal PUBLISHED state (same transaction as the schedule row).
    Publish-now is answered synchronously in the app and publishes no event. `user_id` is the
    user who scheduled the post, and only while they still own the location's Google account."""

    event_name: Literal["gmb.post.published"] = "gmb.post.published"

    user_id: str
    gmb_location_id: str
    post_id: str
    schedule_id: str
    trigger: str = "SCHEDULED"


class GmbPostFailedEvent(BaseEvent):
    """Unified Notifications Phase 1. The FAILED / UNKNOWN / MISSED counterpart of
    `GmbPostPublishedEvent`, same transaction and owner rules. `reason` is the schedule's stable
    failure code (e.g. `PUBLISH_FAILED`, `ACCOUNT_DISCONNECTED`, `OVERDUE`); never Google's error
    text."""

    event_name: Literal["gmb.post.failed"] = "gmb.post.failed"

    user_id: str
    gmb_location_id: str
    post_id: str
    schedule_id: str
    outcome: str
    reason: str | None = None
    trigger: str = "SCHEDULED"


class PaymentSucceededEvent(BaseEvent):
    """Published by payment-service's outbox worker on Razorpay's
    `payment.captured` webhook — covers both a one-time checkout payment
    and a subscription billing-cycle charge (`subscription_id`
    distinguishes the two).
    """

    event_name: Literal["payment.succeeded"] = "payment.succeeded"

    user_id: str
    payment_id: str
    provider_payment_id: str
    provider_order_id: str | None = None
    subscription_id: str | None = None
    plan_id: str
    amount: int
    currency: str = "INR"


class PaymentFailedEvent(BaseEvent):
    """Published by payment-service's outbox worker on Razorpay's
    `payment.failed` webhook."""

    event_name: Literal["payment.failed"] = "payment.failed"

    user_id: str
    payment_id: str | None = None
    provider_payment_id: str | None = None
    provider_order_id: str | None = None
    subscription_id: str | None = None
    plan_id: str
    amount: int
    currency: str = "INR"
    error_code: str | None = None
    error_description: str | None = None


class PaymentRefundedEvent(BaseEvent):
    """Published by payment-service's outbox worker on Razorpay's refund
    webhook (Payment Service 2.0, Phase 4) — recording only, no automatic
    entitlement revocation. Whether a refund should also cancel/expire an
    associated MANUAL subscription is a deliberate follow-up product
    decision, not made here — see `PaymentService.record_refunded`."""

    event_name: Literal["payment.refunded"] = "payment.refunded"

    user_id: str
    payment_id: str
    provider_payment_id: str
    subscription_id: str | None = None
    plan_id: str
    amount: int
    currency: str = "INR"
    is_partial: bool = False


class PaymentDisputeCreatedEvent(BaseEvent):
    """Published by payment-service's outbox worker on Razorpay's dispute/
    chargeback webhook (Payment Service 2.0, Phase 4) — recording only, same
    reasoning as `PaymentRefundedEvent`."""

    event_name: Literal["payment.dispute_created"] = "payment.dispute_created"

    user_id: str
    payment_id: str
    provider_payment_id: str
    amount: int
    currency: str = "INR"
    reason: str | None = None


class SubscriptionCreatedEvent(BaseEvent):
    """Published by payment-service's SubscriptionService right after the
    local row + Razorpay subscription are created — status is `PENDING`
    at this point (no webhook has confirmed anything yet).

    `event_version=2` (Analytics Platform, Phase 2): the plan/amount/
    renewal_mode fields below snapshot the billing facts *as they were at
    this transition* — a consumer computing historical MRR must never
    re-derive them from payment-service's live `Plan` row, since a plan's
    price can change after this event was published. `occurred_at`
    (inherited from `BaseEvent`, set at construction time) already doubles
    as "when this transition took effect," so no separate `effective_at`
    field is needed.
    """

    event_name: Literal["subscription.created"] = "subscription.created"
    event_version: int = 2

    user_id: str
    subscription_id: str
    plan_id: str
    status: str
    trial_end: datetime | None = None
    plan_name: str
    billing_interval: str
    amount: int
    currency: str = "INR"
    renewal_mode: str


class SubscriptionActivatedEvent(BaseEvent):
    """Published when a subscription's first charge succeeds — either
    directly (no trial) or after a trial converts.

    `event_version=2` (Analytics Platform, Phase 2): see
    `SubscriptionCreatedEvent`'s docstring for why the billing-fact fields
    below are snapshotted here rather than left to be re-derived later.
    """

    event_name: Literal["subscription.activated"] = "subscription.activated"
    event_version: int = 2

    user_id: str
    subscription_id: str
    plan_id: str
    current_period_end: datetime | None = None
    previous_status: str
    plan_name: str
    billing_interval: str
    amount: int
    currency: str = "INR"
    renewal_mode: str


class SubscriptionRenewedEvent(BaseEvent):
    """Published on Razorpay's `subscription.charged` webhook for a billing
    cycle after the first (cycle 1 is covered by
    `SubscriptionActivatedEvent`/`TrialStartedEvent` instead).

    `event_version=2` (Analytics Platform, Phase 2): `amount`/`currency`
    already existed (the actual charged amount, which may differ from the
    plan's current price — kept as-is); `plan_name`/`billing_interval`/
    `renewal_mode` are new, same snapshot reasoning as
    `SubscriptionCreatedEvent`.
    """

    event_name: Literal["subscription.renewed"] = "subscription.renewed"
    event_version: int = 2

    user_id: str
    subscription_id: str
    plan_id: str
    payment_id: str
    amount: int
    currency: str = "INR"
    current_period_end: datetime | None = None
    plan_name: str
    billing_interval: str
    renewal_mode: str


class SubscriptionCancelledEvent(BaseEvent):
    """Published when a subscription's status becomes `CANCELLED` — either
    immediately (user cancelled now) or when a `cancel_at_period_end`
    scheduled cancellation actually takes effect.

    `event_version=2` (Analytics Platform, Phase 2): billing-fact fields
    snapshotted for the same reason as `SubscriptionCreatedEvent`;
    `previous_status` additionally lets a churned-MRR consumer distinguish
    "was actually ACTIVE/TRIAL and churned" from "was already PAST_DUE and
    finally gave up" without a second lookup.
    """

    event_name: Literal["subscription.cancelled"] = "subscription.cancelled"
    event_version: int = 2

    user_id: str
    subscription_id: str
    plan_id: str
    cancelled_at: datetime
    cancel_at_period_end: bool = False
    previous_status: str
    plan_name: str
    billing_interval: str
    amount: int
    currency: str = "INR"
    renewal_mode: str


class SubscriptionExpiredEvent(BaseEvent):
    """Published when Razorpay gives up on a subscription entirely
    (`subscription.halted` after exhausted renewal retries, or
    `subscription.completed` if `total_count` cycles are ever reached).

    `event_version=2` (Analytics Platform, Phase 2): same snapshot
    reasoning as `SubscriptionCancelledEvent`.
    """

    event_name: Literal["subscription.expired"] = "subscription.expired"
    event_version: int = 2

    user_id: str
    subscription_id: str
    plan_id: str
    expired_at: datetime
    previous_status: str
    plan_name: str
    billing_interval: str
    amount: int
    currency: str = "INR"
    renewal_mode: str


class SubscriptionPastDueEvent(BaseEvent):
    """Published when a subscription's status becomes `PAST_DUE`: a renewal is
    due and unpaid, and access continues only until `grace_until`.

    - AUTO: Razorpay's `subscription.pending` webhook (a renewal charge
      failed; Razorpay retries, then halts, which publishes
      `subscription.expired`).
    - MANUAL: `subscription_worker`'s sweep, once `current_period_end` has
      passed with no renewal payment (the subscription expires when
      `grace_until` passes unpaid).

    Published once per transition into `PAST_DUE`, never for `PAST_DUE` ->
    `PAST_DUE`, and not for a subscription its owner set to end at period end
    (`cancel_at_period_end`): they chose not to renew, so nothing is "due".
    `grace_until` is None only when the subscription had no
    `current_period_end` (its entitlement then fails closed). Billing facts
    are snapshotted for the same reason as `SubscriptionCreatedEvent`.
    """

    event_name: Literal["subscription.past_due"] = "subscription.past_due"

    user_id: str
    subscription_id: str
    plan_id: str
    previous_status: str
    current_period_end: datetime | None = None
    grace_until: datetime | None = None
    plan_name: str
    billing_interval: str
    amount: int
    currency: str = "INR"
    renewal_mode: str


class TrialStartedEvent(BaseEvent):
    """Published by payment-service when a subscription enters its trial
    period (the mandate was authorized and `plan.trial_days > 0`)."""

    event_name: Literal["trial.started"] = "trial.started"

    user_id: str
    subscription_id: str
    plan_id: str
    trial_end: datetime


class TrialEndedEvent(BaseEvent):
    """Published when a subscription that was in `TRIAL` transitions away
    from it — `converted=True` if the first charge succeeded, `False` if
    it failed while still trialing."""

    event_name: Literal["trial.ended"] = "trial.ended"

    user_id: str
    subscription_id: str
    plan_id: str
    converted: bool


class EntitlementChangedEvent(BaseEvent):
    """Current-state snapshot of a user's subscription entitlement — same
    role as `CapabilityChangedEvent`/`InstagramStatusChangedEvent`: safe
    to replay, idempotent overwrite, the one event a future consumer
    (e.g. automation-service's capability cache) needs to understand
    instead of the entire billing lifecycle. Published by payment-service
    alongside (not instead of) the granular events above, on every
    subscription state transition. Named generically rather than
    `SubscriptionEntitlementChangedEvent` since entitlements could later
    come from sources other than a subscription (promotional credits,
    lifetime purchases, enterprise overrides) without needing a rename.
    """

    event_name: Literal["entitlement.changed"] = "entitlement.changed"

    user_id: str
    subscription_id: str | None = None
    plan_id: str | None = None
    subscription_active: bool
    trial: bool = False
    effective_until: datetime | None = None
    # Payment Service 2.0.2: the current plan's DM watermark config, read
    # from `Plan.features.branding.watermark` at event-construction time.
    # `None` only if the plan has no `branding.watermark` key configured
    # at all — distinct from `WatermarkConfig(enabled=False)`, which means
    # the plan explicitly has watermarking off.
    watermark: WatermarkConfig | None = None
    # Usage & Limits Tracking, Phase 1 (additive, no version bump - same
    # convention as AutomationMatchedEvent.workflow_id): the *effective*
    # limits (plan defaults merged with any subscription-level entitlement
    # override - see subscription_entitlement_overrides), never the raw
    # Plan.limits row. Consumers must never re-derive limits by reading
    # Plan.limits directly; this snapshot is the one source of truth for
    # "what can this user do right now." Empty dict for a Free user (no
    # Subscription row, so no override to merge and no event fired at all
    # - Free's limits are resolved locally by each consumer from its own
    # already-established free-tier default, unchanged by this feature).
    limits: dict[str, int] = Field(default_factory=dict)
    # Follow Gate / Phase 2: the *effective* plan feature flags (plan
    # defaults merged with any subscription-level features_override),
    # domain-grouped exactly like Plan.features (e.g.
    # {"workflow": {"follow_gate": true}}) - a generic passthrough, unlike
    # `watermark` above (which predates this and stays as its own field for
    # backward compatibility). A new plan-gated feature should read this
    # dict, not add another bespoke field. Empty dict for a Free user, same
    # reasoning as `limits` above.
    features: dict = Field(default_factory=dict)
    # The billing period these limits apply to - mirrors
    # Subscription.current_period_start/current_period_end. Informational
    # only (e.g. a "renews on X" UI) - as of Usage & Limits Tracking Phase
    # 8, usage counters are deliberately NOT keyed off this (see
    # sendlo_shared.usage.current_usage_period's docstring for why a
    # billing-cycle anchor can't satisfy yearly-plan monthly resets and
    # upgrade/downgrade usage carry-over at the same time).
    period_start: datetime | None = None
    period_end: datetime | None = None


class FreePlanChangedEvent(BaseEvent):
    """Published once by payment-service (via admin-service's
    `PATCH /admin/plans/free`) whenever the canonical Free `Plan` row
    (`slug="free"`) is updated. Deliberately NOT `EntitlementChangedEvent`
    reused with a sentinel `user_id` - that field is required/non-nullable
    by design for every other consumer, and loosening it would weaken a
    guarantee every other event consumer currently relies on. This event
    carries no `user_id` at all: it is period-agnostic and applies to the
    entire free-tier population, not one user. Consumers (each service's
    own `*_cache_consumer` worker) write this snapshot verbatim to the
    single well-known `entitlement:free_plan` Redis key (see
    `sendlo_shared.cache.entitlement.free_plan_cache_key`) - O(1) regardless
    of free-tier population size, never a per-user fan-out. See
    `docs/SUPER_ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md` §A8/§6e for the
    full design.
    """

    event_name: Literal["plan.free_changed"] = "plan.free_changed"

    plan_id: str
    limits: dict[str, int] = Field(default_factory=dict)
    features: dict = Field(default_factory=dict)


# ----------------------------------------------------------------------
# Review Collector (review-service) — RC-1 vocabulary.
#
# Only the first three funnel steps are published in RC-1. RC-2 added
# `review.service_selected`, `review.question_answered`,
# `review.questionnaire_completed`; RC-2 AI added the config-time
# `review.questionnaire_published`; RC-3 added `review.private_feedback_submitted`
# and `review.review_collected` (the two terminal funnel steps); RC-4 added
# `review.review_generated`, `review.review_generation_failed`,
# `review.review_edited`; RC-5 added `review.review_copied` and
# `review.google_redirected` (Sendlo never submits to Google — these are
# copy / handoff beacons). Nothing further is reserved.
#
# Every event carries the full correlation chain
# (`business_id -> location_id -> campaign_id -> session_id`) as plain
# string ids — never a foreign key, matching every other cross-service
# reference in this codebase — so campaign/location/rating drill-down is
# possible downstream without a join back into review-service, and without
# any customer PII on the bus. `review-service` publishes these through a
# transactional outbox (`review.review_outbox`), so the owner-facing
# dashboard never depends on RabbitMQ delivery.
# ----------------------------------------------------------------------
class ReviewPageViewedEvent(BaseEvent):
    """Published by review-service when a customer opens a campaign's public
    review page (`GET /api/v1/r/{public_token}`). One event per resolved
    page load of an active campaign; inactive/unknown tokens publish
    nothing.
    """

    event_name: Literal["review.page_viewed"] = "review.page_viewed"

    business_id: str
    location_id: str
    campaign_id: str
    public_token: str
    device: str | None = None
    referrer: str | None = None


class ReviewSessionStartedEvent(BaseEvent):
    """Published by review-service when a customer begins a review session
    (`POST /api/v1/r/{public_token}/session`) — the "Started" step of the
    funnel, distinct from a bare page view.
    """

    event_name: Literal["review.session_started"] = "review.session_started"

    business_id: str
    location_id: str
    campaign_id: str
    session_id: str
    device: str | None = None
    referrer: str | None = None


class ReviewRatingSelectedEvent(BaseEvent):
    """Published by review-service when the customer submits their star
    rating (`POST /api/v1/r/{public_token}/rating`). Carries the rating and
    the server-decided `route` (`GOOGLE` for 4-5, `PRIVATE` for 1-3) so a
    consumer can build the rating distribution and the
    happy-path/private-feedback split without re-deriving the threshold.
    """

    event_name: Literal["review.rating_selected"] = "review.rating_selected"

    business_id: str
    location_id: str
    campaign_id: str
    session_id: str
    rating: int
    route: Literal["GOOGLE", "PRIVATE"]


class ReviewServiceSelectedEvent(BaseEvent):
    """Published by review-service (RC-2) when a customer on the GOOGLE
    route picks the service(s) they used, before the service-specific
    questionnaire. `question_set_version_ids` records exactly which
    immutable questionnaire version each service was pinned to for this
    session.
    """

    event_name: Literal["review.service_selected"] = "review.service_selected"

    business_id: str
    location_id: str
    campaign_id: str
    session_id: str
    service_ids: list[str]
    service_slugs: list[str]
    question_set_version_ids: list[str]


class ReviewQuestionAnsweredEvent(BaseEvent):
    """Published by review-service (RC-2) the first time a given
    questionnaire question is answered in a session. Deliberately carries
    no answer content (a text answer can be personal) — only which
    question, of which pinned version, and its type.
    """

    event_name: Literal["review.question_answered"] = "review.question_answered"

    business_id: str
    location_id: str
    campaign_id: str
    session_id: str
    question_id: str
    question_set_version_id: str
    question_kind: Literal["SINGLE_SELECT", "MULTI_SELECT", "TEXT"]


class ReviewQuestionnaireCompletedEvent(BaseEvent):
    """Published by review-service (RC-2) when every required question
    across the session's selected services has a valid answer and the
    customer completes the questionnaire.
    """

    event_name: Literal["review.questionnaire_completed"] = "review.questionnaire_completed"

    business_id: str
    location_id: str
    campaign_id: str
    session_id: str
    service_ids: list[str]
    question_count: int
    answered_count: int


class ReviewQuestionnairePublishedEvent(BaseEvent):
    """Published by review-service (RC-2 AI) when a questionnaire version
    goes live for a service — via the admin bulk-upsert (`generated_by`
    MANUAL) or by publishing an AI-generated draft (`generated_by` AI).

    This is a **configuration-time** event, not a customer-funnel event, so
    it carries no session/campaign/location — only which service, which
    version, and how it was authored. Carries no question text.
    `business_id` is null for the global catalog template and set for a
    per-business questionnaire override.
    """

    event_name: Literal["review.questionnaire_published"] = "review.questionnaire_published"

    business_id: str | None = None
    service_id: str
    service_slug: str
    question_set_version_id: str
    previous_version_id: str | None = None
    generated_by: Literal["MANUAL", "AI"]
    question_count: int


class ReviewNicheQuestionnairePublishedEvent(BaseEvent):
    """RC-8: published by review-service when a **combined** (niche-scoped)
    questionnaire version goes live — the niche-level sibling of
    `ReviewQuestionnairePublishedEvent`. A combined questionnaire applies
    to every service selected in a session under that niche at once,
    rather than one service, so this carries `niche_id`/`niche_slug`
    instead of `service_id`/`service_slug`. Same configuration-time-only,
    no-question-text discipline as its per-service sibling.
    `business_id` is null for the niche's global template and set for a
    per-business override of that niche's combined questionnaire.
    """

    event_name: Literal["review.niche_questionnaire_published"] = (
        "review.niche_questionnaire_published"
    )

    business_id: str | None = None
    niche_id: str
    niche_slug: str
    question_set_version_id: str
    previous_version_id: str | None = None
    generated_by: Literal["MANUAL", "AI"]
    question_count: int


class ReviewPrivateFeedbackSubmittedEvent(BaseEvent):
    """Published by review-service (RC-3) when a customer on the PRIVATE
    route (rating 1-3) submits their private feedback
    (`POST /api/v1/r/{public_token}/feedback`). The terminal step of the
    private-feedback branch.

    Deliberately carries NO feedback text — only the rating, the new
    `private_feedback` row id, and the text length. Emitted exactly once,
    on first submission; an idempotent replay emits nothing.

    `event_version=2` (Phase 1B, owner notifications): adds `user_id`, the
    business owner (`review.businesses.user_id`), resolved server-side from
    the campaign -> location -> business chain at event creation. It is the
    notification recipient; it is never the (anonymous) customer. Optional
    only so that version-1 rows already sitting in the review outbox still
    validate on retry — every new event carries it.
    """

    event_name: Literal["review.private_feedback_submitted"] = "review.private_feedback_submitted"
    event_version: int = 2

    user_id: str | None = None
    business_id: str
    location_id: str
    campaign_id: str
    session_id: str
    rating: int
    private_feedback_id: str
    text_length: int


class ReviewCollectedEvent(BaseEvent):
    """Published by review-service (RC-3) when a customer on the GOOGLE
    route (rating 4-5) submits their own words after completing the
    questionnaire (`POST /api/v1/r/{public_token}/words`). The terminal
    step of the happy-path branch.

    Deliberately carries NO customer words — only the rating, the new
    `review_collections` row id, the pinned service / questionnaire-version
    ids and answer counts (all server-derived from the session's RC-2
    pinned record, never from the client), and the length of the words.
    Emitted exactly once, on first submission; an idempotent replay emits
    nothing.

    `event_version=2` (Phase 1B, owner notifications): adds `user_id`, the
    business owner — same meaning and source as on
    `ReviewPrivateFeedbackSubmittedEvent`.
    """

    event_name: Literal["review.review_collected"] = "review.review_collected"
    event_version: int = 2

    user_id: str | None = None
    business_id: str
    location_id: str
    campaign_id: str
    session_id: str
    rating: int
    review_collection_id: str
    service_ids: list[str]
    question_set_version_ids: list[str]
    question_count: int
    answered_count: int
    words_length: int


class ReviewGeneratedEvent(BaseEvent):
    """Published by review-service (RC-4) on every SUCCEEDED AI-review
    generation attempt for a GOOGLE / 4-5 star session, including every
    regeneration. Consumers use `attempt` to distinguish the initial
    success from regenerations — there is no separate "regenerated" event.

    Carries NO review text — only the rating, the new `generated_reviews`
    row id, the attempt number, the provider/model, and the text length.
    """

    event_name: Literal["review.review_generated"] = "review.review_generated"

    business_id: str
    location_id: str
    campaign_id: str
    session_id: str
    rating: int
    generated_review_id: str
    attempt: int
    provider: str
    model: str
    generated_text_length: int


class ReviewGenerationFailedEvent(BaseEvent):
    """Published by review-service (RC-4) on every FAILED AI-review
    generation attempt — an ops / abuse signal. `error_kind` is the
    internal taxonomy (`TIMEOUT`, `PROVIDER_UNAVAILABLE`, `PROVIDER_AUTH`,
    `PROVIDER_ERROR`, `MALFORMED_OUTPUT`, `OUTPUT_VALIDATION`).

    A failed attempt never changes the session or the RC-3 review record.
    Carries NO text.
    """

    event_name: Literal["review.review_generation_failed"] = "review.review_generation_failed"

    business_id: str
    location_id: str
    campaign_id: str
    session_id: str
    attempt: int
    error_kind: str


class ReviewEditedEvent(BaseEvent):
    """Published by review-service (RC-4) the first time a customer edits a
    given generated review (`PUT /api/v1/r/{public_token}/review/text`).
    Re-saving the same attempt's edit emits nothing.

    Carries NO edited text — only the `generated_reviews` row id and the
    edited length.
    """

    event_name: Literal["review.review_edited"] = "review.review_edited"

    business_id: str
    location_id: str
    campaign_id: str
    session_id: str
    generated_review_id: str
    edited_text_length: int


class ReviewCopiedEvent(BaseEvent):
    """Published by review-service (RC-5) on every successful
    `POST /api/v1/r/{public_token}/review/copy` — the customer copied their
    finished review. Emitted on every call, not just the first; `copy_count`
    carries the running total.

    Carries NO review text — only the `generated_reviews` row id, a coarse
    `source` flag (was the copied text the customer's edit or the raw AI
    text), the effective text length, and the count.
    """

    event_name: Literal["review.review_copied"] = "review.review_copied"

    business_id: str
    location_id: str
    campaign_id: str
    session_id: str
    generated_review_id: str
    source: Literal["GENERATED", "EDITED"]
    effective_text_length: int
    copy_count: int


class ReviewGoogleRedirectedEvent(BaseEvent):
    """Published by review-service (RC-5) on every successful
    `POST /api/v1/r/{public_token}/review/redirect` — the customer was
    handed the business's configured Google review URL. **Sendlo does not
    submit the review to Google**; this only records that the handoff
    happened. Emitted on every call; `redirect_count` carries the total.

    Carries NO review text and NO URL — only the `generated_reviews` row id
    and the count.
    """

    event_name: Literal["review.google_redirected"] = "review.google_redirected"

    business_id: str
    location_id: str
    campaign_id: str
    session_id: str
    generated_review_id: str
    redirect_count: int


EVENT_REGISTRY: dict[str, type[BaseEvent]] = {
    InstagramAccountConnectedEvent.model_fields["event_name"].default: InstagramAccountConnectedEvent,
    InstagramAccountProfileSnapshotEvent.model_fields["event_name"].default: InstagramAccountProfileSnapshotEvent,
    CommentReceivedEvent.model_fields["event_name"].default: CommentReceivedEvent,
    AutomationMatchedEvent.model_fields["event_name"].default: AutomationMatchedEvent,
    InstagramMessageReceivedEvent.model_fields["event_name"].default: InstagramMessageReceivedEvent,
    InstagramPostbackReceivedEvent.model_fields["event_name"].default: InstagramPostbackReceivedEvent,
    WhatsAppMessageReceivedEvent.model_fields["event_name"].default: WhatsAppMessageReceivedEvent,
    WhatsAppMessageStatusEvent.model_fields["event_name"].default: WhatsAppMessageStatusEvent,
    DMSentEvent.model_fields["event_name"].default: DMSentEvent,
    PublicReplySentEvent.model_fields["event_name"].default: PublicReplySentEvent,
    LinkClickedEvent.model_fields["event_name"].default: LinkClickedEvent,
    WorkflowPublishedEvent.model_fields["event_name"].default: WorkflowPublishedEvent,
    WorkflowStepStartedEvent.model_fields["event_name"].default: WorkflowStepStartedEvent,
    WorkflowStepCompletedEvent.model_fields["event_name"].default: WorkflowStepCompletedEvent,
    WorkflowStepFailedEvent.model_fields["event_name"].default: WorkflowStepFailedEvent,
    WorkflowCompletedEvent.model_fields["event_name"].default: WorkflowCompletedEvent,
    FollowGateCheckedEvent.model_fields["event_name"].default: FollowGateCheckedEvent,
    UserRegisteredEvent.model_fields["event_name"].default: UserRegisteredEvent,
    UserLoggedInEvent.model_fields["event_name"].default: UserLoggedInEvent,
    AuthSecurityEvent.model_fields["event_name"].default: AuthSecurityEvent,
    AuthSessionRevokedEvent.model_fields["event_name"].default: AuthSessionRevokedEvent,
    CapabilityChangedEvent.model_fields["event_name"].default: CapabilityChangedEvent,
    InstagramStatusChangedEvent.model_fields["event_name"].default: InstagramStatusChangedEvent,
    GmbReviewDiscoveredEvent.model_fields["event_name"].default: GmbReviewDiscoveredEvent,
    GmbStatusChangedEvent.model_fields["event_name"].default: GmbStatusChangedEvent,
    GmbReplyPublishedEvent.model_fields["event_name"].default: GmbReplyPublishedEvent,
    GmbPostPublishedEvent.model_fields["event_name"].default: GmbPostPublishedEvent,
    GmbPostFailedEvent.model_fields["event_name"].default: GmbPostFailedEvent,
    PaymentSucceededEvent.model_fields["event_name"].default: PaymentSucceededEvent,
    PaymentFailedEvent.model_fields["event_name"].default: PaymentFailedEvent,
    PaymentRefundedEvent.model_fields["event_name"].default: PaymentRefundedEvent,
    PaymentDisputeCreatedEvent.model_fields["event_name"].default: PaymentDisputeCreatedEvent,
    SubscriptionCreatedEvent.model_fields["event_name"].default: SubscriptionCreatedEvent,
    SubscriptionActivatedEvent.model_fields["event_name"].default: SubscriptionActivatedEvent,
    SubscriptionRenewedEvent.model_fields["event_name"].default: SubscriptionRenewedEvent,
    SubscriptionCancelledEvent.model_fields["event_name"].default: SubscriptionCancelledEvent,
    SubscriptionExpiredEvent.model_fields["event_name"].default: SubscriptionExpiredEvent,
    SubscriptionPastDueEvent.model_fields["event_name"].default: SubscriptionPastDueEvent,
    TrialStartedEvent.model_fields["event_name"].default: TrialStartedEvent,
    TrialEndedEvent.model_fields["event_name"].default: TrialEndedEvent,
    EntitlementChangedEvent.model_fields["event_name"].default: EntitlementChangedEvent,
    FreePlanChangedEvent.model_fields["event_name"].default: FreePlanChangedEvent,
    ReviewPageViewedEvent.model_fields["event_name"].default: ReviewPageViewedEvent,
    ReviewSessionStartedEvent.model_fields["event_name"].default: ReviewSessionStartedEvent,
    ReviewRatingSelectedEvent.model_fields["event_name"].default: ReviewRatingSelectedEvent,
    ReviewServiceSelectedEvent.model_fields["event_name"].default: ReviewServiceSelectedEvent,
    ReviewQuestionAnsweredEvent.model_fields["event_name"].default: ReviewQuestionAnsweredEvent,
    ReviewQuestionnaireCompletedEvent.model_fields["event_name"].default: ReviewQuestionnaireCompletedEvent,
    ReviewQuestionnairePublishedEvent.model_fields["event_name"].default: ReviewQuestionnairePublishedEvent,
    ReviewNicheQuestionnairePublishedEvent.model_fields[
        "event_name"
    ].default: ReviewNicheQuestionnairePublishedEvent,
    ReviewPrivateFeedbackSubmittedEvent.model_fields["event_name"].default: ReviewPrivateFeedbackSubmittedEvent,
    ReviewCollectedEvent.model_fields["event_name"].default: ReviewCollectedEvent,
    ReviewGeneratedEvent.model_fields["event_name"].default: ReviewGeneratedEvent,
    ReviewGenerationFailedEvent.model_fields["event_name"].default: ReviewGenerationFailedEvent,
    ReviewEditedEvent.model_fields["event_name"].default: ReviewEditedEvent,
    ReviewCopiedEvent.model_fields["event_name"].default: ReviewCopiedEvent,
    ReviewGoogleRedirectedEvent.model_fields["event_name"].default: ReviewGoogleRedirectedEvent,
}
