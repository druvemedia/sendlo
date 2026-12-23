"""Unified Notifications Phase 1 — what each bound domain event means for notifications.

`RulesEngineService.handle_event` consults five tables, all keyed by name and all explicit:

* `EVENT_EXTRACTORS` (event_name -> variables): the only fields a template may use
  (`app/core/variable_allowlist.py` lists the same names per notification_key). Variables are
  ids, fixed wording chosen here, formatted amounts and dates — never free text from a provider,
  a review, a reply or a post.
* `EVENT_GATES` (event_name -> bool): code-level rules for "this event must never notify
  anyone", applied before any rule. They are not admin-editable on purpose: first-sync
  suppression, replays, abandoned checkouts and failed sign-ins are safety rules, not preferences.
* `CONDITION_FIELDS` (event_name -> fields a rule's `condition` may test). A rule's condition is
  `{"<field>": value}` or `{"<field>": [values]}`, every key must match; an unknown field never
  matches (fail closed).
* `CONDITION_TRANSITIONS` (event_name -> (condition, subject, active)) and
  `NOTIFY_ON_ACTIVATION` (notification_key -> condition): a notification that is sent only when
  its condition turns from resolved to unresolved, so one unresolved condition is announced once
  (`notification_condition_states`).
* `COLLAPSE_KEYS` (notification_key -> key): burst control and idempotency in one. The key
  replaces the event id as the delivery's `triggering_event_id`, so the existing unique indexes
  let only the first event of a burst (same subject, same time window) create a notification;
  the rest are duplicate no-ops. Windows are fixed UTC buckets.

High-volume events (`comment.received`, `automation.matched`, `dm.sent`, `public_reply.sent`,
`instagram_message.received`) are deliberately NOT bound by the consumer at all: there is no
per-event notification for them (see `NEVER_BOUND_HIGH_VOLUME_EVENTS`).
"""

import hashlib
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.core.config import Settings
from sendlo_shared.event_bus import BaseEvent

# ------------------------------------------------------------------------------------------- policy constants
# A review is news only if Google says it was written within this window (a backfill, a delayed sync or a
# partial first sync can surface old reviews as "new" to Sendlo).
GMB_REVIEW_MAX_AGE = timedelta(days=7)

# Instagram status reasons that are real changes. `rebuild` (an operational replay of current state) and a
# missing reason (an image from before Phase 1) never notify and never change condition state.
INSTAGRAM_CHANGE_REASONS = frozenset({"oauth_connected", "user_disconnected", "token_refresh_failed", "token_refreshed"})

# Security actions worth telling the account owner about. LOGIN_FAILED is excluded (anyone who knows a phone
# number could trigger it: noise and an abuse vector); PASSWORD_CHANGED is no longer published (OTP-only).
SECURITY_ALERTS: dict[str, tuple[str, str]] = {
    "PHONE_CHANGED": (
        "Phone number changed",
        "The phone number on your Sendlo account was changed. If this wasn't you, check your account security now.",
    ),
    "EMAIL_CHANGED": (
        "Email address changed",
        "The email address on your Sendlo account was changed. If this wasn't you, check your account security now.",
    ),
    "SESSIONS_REVOKED": (
        "Signed out on all devices",
        "Your Sendlo account was signed out on every device. If this wasn't you, check your account security now.",
    ),
    "GOOGLE_LINKED": (
        "Google sign-in added",
        "Google sign-in was linked to your Sendlo account. If this wasn't you, check your account security now.",
    ),
    "GOOGLE_UNLINKED": (
        "Google sign-in removed",
        "Google sign-in was removed from your Sendlo account. If this wasn't you, check your account security now.",
    ),
}

# Subscription states a user actually had access in. A PENDING row expiring or being cancelled is an
# abandoned or refused checkout, not a plan the user lost.
SUBSCRIPTION_HELD_STATES = frozenset({"ACTIVE", "TRIAL", "PAST_DUE"})

# Scheduled-post failure codes (gmb-service `GmbPostScheduleService`) -> owner-safe wording. Never Google's text.
GMB_POST_FAILURE_MESSAGES: dict[str, str] = {
    "PUBLISH_FAILED": "Google did not accept the post.",
    "PUBLISH_OUTCOME_UNKNOWN": "We couldn't confirm whether Google published it. Check your Business Profile before trying again.",
    "OVERDUE": "It could not be published at its scheduled time, so it was not published late.",
    "ACCOUNT_DISCONNECTED": "Your Google account is disconnected. Reconnect it, then publish or schedule the post again.",
    "LOCATION_DISABLED": "The business location is no longer enabled in Sendlo.",
    "LOCATION_CONTENT_EXPIRED": "Your business location needs to be refreshed in Sendlo before posts can be published.",
    "IMAGE_UNAVAILABLE": "The post's image is no longer available.",
    "POST_NOT_APPROVED": "The post is no longer approved.",
    "CONSENT_REVOKED": "Post automation consent was withdrawn, so the automatic post was not published.",
    "AUTOMATION_DISABLED": "Post automation was turned off, so the automatic post was not published.",
}
GMB_POST_FAILURE_FALLBACK = "Open the post in Sendlo to see what happened."

# Phase 1B: review-service ratings are 1-5 (1-3 private route, 4-5 Google route).
REVIEW_RATINGS = range(1, 6)

# High-volume events with no per-event notification. The consumer must never bind them (a test checks).
NEVER_BOUND_HIGH_VOLUME_EVENTS = frozenset(
    {"comment.received", "automation.matched", "dm.sent", "public_reply.sent", "instagram_message.received",
     "instagram_postback.received", "whatsapp_message.received", "whatsapp_message.status"}
)


# ------------------------------------------------------------------------------------------------- helpers
def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def hour_bucket(value: datetime) -> str:
    return _utc(value).strftime("%Y-%m-%dT%H")


def day_bucket(value: datetime) -> str:
    return _utc(value).strftime("%Y-%m-%d")


def ten_minute_bucket(value: datetime) -> str:
    v = _utc(value)
    return f"{v.strftime('%Y-%m-%dT%H')}:{v.minute // 10}"


def collapse_key(*parts: str) -> str:
    """`triggering_event_id` is String(150); hash anything longer (deterministic)."""
    key = "collapse:" + ":".join(parts)
    if len(key) <= 150:
        return key
    return "collapse:sha256:" + hashlib.sha256(key.encode()).hexdigest()


def format_amount(amount: int, currency: str) -> str:
    """Amounts arrive in the smallest currency unit (paise for INR; payment-service `Plan.amount`)."""
    major = amount / 100
    if currency.upper() == "INR":
        return f"\u20b9{major:,.2f}"
    return f"{major:,.2f} {currency.upper()}"


def format_date(value: datetime | None) -> str:
    return _utc(value).strftime("%d %b %Y") if value is not None else "soon"


def _instagram_label(username: str | None) -> str:
    return f"@{username}" if username else "Your Instagram account"


def payment_deadline(grace_until: datetime | None) -> str:
    """Completes "Pay ... to keep your paid features". No deadline means the subscription had no period end,
    and its entitlement already failed closed (payment-service `_entitlement_event`)."""
    return f"by {format_date(grace_until)}" if grace_until is not None else "now"


# ------------------------------------------------------------------------------------------------ extractors
_Extractor = Callable[[BaseEvent, Settings], dict]

EVENT_EXTRACTORS: dict[str, _Extractor] = {
    "gmb.review.discovered": lambda e, s: {"gmb_review_id": e.gmb_review_id},
    "gmb.reply.published": lambda e, s: {"gmb_review_id": e.gmb_review_id},
    "gmb.post.published": lambda e, s: {"post_id": e.post_id},
    "gmb.post.failed": lambda e, s: {
        "post_id": e.post_id,
        "failure_message": GMB_POST_FAILURE_MESSAGES.get(e.reason or "", GMB_POST_FAILURE_FALLBACK),
    },
    "gmb.status.changed": lambda e, s: {},
    # Phase 1B: the business id (for the inbox link) and the star rating only. Never the feedback text, the
    # customer's words or anything about the customer: the event carries none of them, and nothing here adds any.
    "review.private_feedback_submitted": lambda e, s: {"business_id": e.business_id, "rating": str(e.rating)},
    "review.review_collected": lambda e, s: {"business_id": e.business_id, "rating": str(e.rating)},
    "instagram_account.connected": lambda e, s: {"account_label": _instagram_label(e.username)},
    "instagram_status.changed": lambda e, s: {"account_label": _instagram_label(e.username)},
    "auth.security_event": lambda e, s: {
        "security_title": SECURITY_ALERTS[e.action][0], "security_message": SECURITY_ALERTS[e.action][1],
    },
    "payment.succeeded": lambda e, s: {"amount": format_amount(e.amount, e.currency)},
    "payment.failed": lambda e, s: {"amount": format_amount(e.amount, e.currency)},
    "payment.refunded": lambda e, s: {
        "amount": format_amount(e.amount, e.currency), "refund_kind": "A partial refund" if e.is_partial else "A refund",
    },
    "subscription.activated": lambda e, s: {"plan_name": e.plan_name},
    "subscription.renewed": lambda e, s: {"plan_name": e.plan_name, "amount": format_amount(e.amount, e.currency)},
    "subscription.cancelled": lambda e, s: {"plan_name": e.plan_name},
    "subscription.expired": lambda e, s: {"plan_name": e.plan_name},
    "subscription.past_due": lambda e, s: {
        "plan_name": e.plan_name, "amount": format_amount(e.amount, e.currency),
        "payment_deadline": payment_deadline(e.grace_until),
    },
    "trial.started": lambda e, s: {"trial_end": format_date(e.trial_end)},
}


# ---------------------------------------------------------------------------------------------------- gates
_Gate = Callable[[BaseEvent, datetime], bool]


def _review_is_news(e, now: datetime) -> bool:
    if not e.is_new or e.initial_sync is not False or e.google_create_time is None:
        return False  # an update, the first backfill, or an image from before Phase 1 (cause unknown)
    return now - _utc(e.google_create_time) <= GMB_REVIEW_MAX_AGE


def _is_uuid(value: str | None) -> bool:
    try:
        uuid.UUID(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, AttributeError):
        return False
    return True


def _owner_review_outcome(e, now: datetime) -> bool:
    """Phase 1B. `business_id` goes into the notification's link, so it must be a real id; the rating goes
    into the text. The owner (`user_id`) is checked by the rules engine itself."""
    return _is_uuid(e.business_id) and e.rating in REVIEW_RATINGS


def _private_feedback_outcome(e, now: datetime) -> bool:
    """As `_owner_review_outcome`, and the feedback record's id must be real too: the in-app notification is
    keyed on it (one per record), so a missing or made-up id must not create or suppress one."""
    return _owner_review_outcome(e, now) and _is_uuid(e.private_feedback_id)


EVENT_GATES: dict[str, _Gate] = {
    "gmb.review.discovered": _review_is_news,
    "gmb.status.changed": lambda e, now: not e.connected,
    # Publish-now is answered in the app; only scheduled outcomes happen while the owner is away.
    "gmb.post.published": lambda e, now: e.trigger == "SCHEDULED",
    "gmb.post.failed": lambda e, now: e.trigger == "SCHEDULED",
    "review.private_feedback_submitted": _private_feedback_outcome,
    "review.review_collected": _owner_review_outcome,
    "instagram_status.changed": lambda e, now: e.reason in INSTAGRAM_CHANGE_REASONS and bool(e.instagram_account_id),
    "auth.security_event": lambda e, now: e.action in SECURITY_ALERTS,
    # A subscription charge is announced by its subscription event; only a payment outside one is a receipt.
    "payment.succeeded": lambda e, now: e.subscription_id is None,
    "subscription.cancelled": lambda e, now: e.previous_status in SUBSCRIPTION_HELD_STATES,
    "subscription.expired": lambda e, now: e.previous_status in SUBSCRIPTION_HELD_STATES,
    # payment-service publishes it only on entering PAST_DUE from a plan the user held; anything else is not a
    # renewal the user owes.
    "subscription.past_due": lambda e, now: e.previous_status in {"ACTIVE", "TRIAL"},
}


# ---------------------------------------------------------------------------------------------- conditions
CONDITION_FIELDS: dict[str, frozenset[str]] = {
    "instagram_status.changed": frozenset({"reason", "connected", "token_expired"}),
    "gmb.reply.published": frozenset({"origin"}),
    "gmb.post.failed": frozenset({"outcome", "reason"}),
    "auth.security_event": frozenset({"action"}),
}


def matches_condition(event: BaseEvent, condition: dict) -> bool:
    allowed = CONDITION_FIELDS.get(event.event_name, frozenset())
    for field, expected in condition.items():
        if field not in allowed:
            return False
        actual = getattr(event, field, None)
        if isinstance(expected, list):
            if actual not in expected:
                return False
        elif actual != expected:
            return False
    return True


@dataclass(frozen=True)
class ConditionUpdate:
    condition_key: str
    subject_key: str
    active: bool


INSTAGRAM_RECONNECT_REQUIRED = "instagram_reconnect_required"

CONDITION_TRANSITIONS: dict[str, Callable[[BaseEvent], ConditionUpdate | None]] = {
    # Only a confirmed refresh failure opens it; a reconnect, a successful refresh or the owner's own
    # disconnect closes it. Gated events only, so `reason` is a known change and the account id is set.
    "instagram_status.changed": lambda e: ConditionUpdate(
        INSTAGRAM_RECONNECT_REQUIRED, e.instagram_account_id, active=e.reason == "token_refresh_failed"
    ),
}

NOTIFY_ON_ACTIVATION: dict[str, str] = {"instagram_connection_lost": INSTAGRAM_RECONNECT_REQUIRED}


# ----------------------------------------------------------------------------------------------- collapse
COLLAPSE_KEYS: dict[str, Callable[[BaseEvent], str]] = {
    # Repeated failures of one automation: one notification per automation per hour.
    "workflow_failed": lambda e: collapse_key("workflow_failed", e.automation_id, hour_bucket(e.occurred_at)),
    # Keyed on the review's Google creation hour, not the event: the same review rediscovered (a sync rolled
    # back after publishing) maps to the same key, and a burst of reviews in one hour is one notification.
    "gmb_review_received": lambda e: collapse_key("gmb_review", e.gmb_location_id, hour_bucket(e.google_create_time)),
    "gmb_reply_published": lambda e: collapse_key("gmb_reply", e.gmb_location_id, hour_bucket(e.occurred_at)),
    "gmb_post_published": lambda e: collapse_key("gmb_post_published", e.gmb_location_id, hour_bucket(e.occurred_at)),
    "gmb_post_failed": lambda e: collapse_key("gmb_post_failed", e.gmb_location_id, hour_bucket(e.occurred_at)),
    "gmb_connection_lost": lambda e: collapse_key("gmb_connection_lost", e.gmb_account_id, day_bucket(e.occurred_at)),
    # Phase 1B private feedback: two rules on the same event, so each channel has its own key.
    # In-app: one per feedback record, whatever event carries it (a redelivery, an outbox retry, or the same record
    # published again under a new event id), so every submission shows with its own rating and none twice.
    "review_private_feedback_received": lambda e: collapse_key("review_private_feedback", e.private_feedback_id),
    # Email: at most one per business per UTC hour of the submission (`occurred_at`, set when review-service
    # enqueues the event and kept on every outbox retry). The email names no rating; the inbox lists every one.
    "review_private_feedback_email": lambda e: collapse_key(
        "review_private_feedback_email", e.business_id, hour_bucket(e.occurred_at)
    ),
    # Phase 1B collected reviews: one per business per UTC hour of the submission, as above.
    "review_collected": lambda e: collapse_key("review_collected", e.business_id, hour_bucket(e.occurred_at)),
    "account_security_alert": lambda e: collapse_key("security", e.action, ten_minute_bucket(e.occurred_at)),
    # Retries of one checkout order: one notification per payment row.
    "payment_failed": lambda e: collapse_key("payment_failed", e.payment_id or e.provider_order_id or e.event_id),
    # One per subscription per billing period: a redelivery, or the same transition published again after a
    # subscription_worker pass was retried, carries a new event id but the same period.
    "subscription_past_due": lambda e: collapse_key(
        "subscription_past_due", e.subscription_id,
        _utc(e.current_period_end).isoformat() if e.current_period_end is not None else e.event_id,
    ),
}
