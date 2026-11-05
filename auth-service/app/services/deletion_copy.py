"""User-facing wording for Sendlo V1.1.4 account deletion — the ONE source
for the info endpoint, status views, emails and the public page, so every
surface says the same (legally reviewed) thing.

Accuracy rules (docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md §4, §7, and
product decision D6 of 2026-11-06):
- account deletion removes the ACCOUNT and its ACCESS; it is NOT the erasure
  of all historical data. Reviews, customer feedback, review and business
  records collected through Sendlo are RETAINED, and neither the deleted
  person nor a new account registered with the same email or phone gets
  access to them;
- never claim everything is deleted: payment records are retained, content
  already published on Google stays on Google;
- never invent retention periods (`account_deletion_retention_notice` is a
  setting, default wording says periods are being finalised);
- approval never shortens the 7-day cancellation window;
- "completed" is only ever said for a request whose status is COMPLETED.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.config import Settings
from app.models.account_deletion_request import AccountDeletionRequest
from app.models.enums import DeletionRejectionReason, DeletionRequestStatus


@dataclass(frozen=True)
class Category:
    code: str
    label: str
    final_state: str  # what "done" means: deleted | retained | access_revoked | blocked
    note: str | None = None


#: Every kind of data the deletion covers, in the order shown to users.
CATEGORIES: tuple[Category, ...] = (
    Category("account", "Your Sendlo account, login details and profile photo", "deleted"),
    Category("account_access", "Your access to Sendlo and to everything held under this account", "access_revoked",
             "You will no longer be able to sign in. A new account created later with the same email or phone "
             "is a new account: it does not get access to anything from this one."),
    Category("automations", "Automations and message templates", "deleted"),
    Category("instagram", "Instagram connection and its message history", "deleted",
             "Messages already sent through Instagram stay in those conversations on Instagram."),
    Category("whatsapp", "WhatsApp connection and conversations", "deleted",
             "Messages already delivered stay on your customers' devices."),
    Category("messaging_events", "Messages and comments Sendlo received from Instagram and WhatsApp", "deleted"),
    Category("google_business_profile",
             "Google Business Profile records Sendlo stored (locations, reviews, replies, posts)", "retained",
             "Sendlo's access to your Google account is revoked and the stored credentials are destroyed. The "
             "records are kept as historical business records and are not accessible to any account. Posts and "
             "review replies already published to Google remain on Google; Sendlo does not remove them."),
    Category("review_collector", "Review Collector businesses, campaigns, images and settings", "retained",
             "Collection stops immediately. These records are kept as historical business records."),
    Category("review_customer_data", "Reviews and private feedback your customers gave through Sendlo", "retained",
             "Kept as historical records. They are not deleted and are not transferred to any other account."),
    Category("notifications", "Notification settings and history", "deleted"),
    Category("usage", "Usage counters", "deleted"),
    Category("analytics", "Analytics about your account", "deleted"),
    Category("billing_mandates", "Auto-renewing subscriptions", "deleted",
             "Stopped with the payment provider, so no further charges are made."),
    Category("billing_records", "Payment and invoice records", "retained",
             "Kept for accounting and tax obligations (see the retention notice)."),
)
CATEGORY_CODES = {c.code for c in CATEGORIES}
PROGRESS_STATES = ("pending", "in_progress", "deleted", "retained", "access_revoked", "blocked", "failed")

_REJECTION_TEXT = {
    DeletionRejectionReason.LEGAL_HOLD.value: "a legal hold (for example a court order or regulator request)",
    DeletionRejectionReason.ACTIVE_FRAUD_OR_ABUSE_INVESTIGATION.value: "an active fraud or abuse investigation",
    DeletionRejectionReason.OPEN_PAYMENT_DISPUTE.value: "an open payment dispute",
    DeletionRejectionReason.REQUESTER_IDENTITY_NOT_VERIFIED.value: "we could not verify who made the request",
}


_RETAINED_SUMMARY = (
    "What is kept: reviews, customer feedback, review and business records collected through Sendlo, and "
    "payment and invoice records. They are kept as historical records, are not accessible through your deleted "
    "account, and are not transferred to any new account, even one created with the same email or phone."
)


# ---------------------------------------------------------------------------
# Time formatting
# ---------------------------------------------------------------------------
def format_time(value: datetime, settings: Settings) -> str:
    """'Thu 12 Nov 2026, 14:30 IST (09:00 UTC)'. Falls back to UTC only if
    the configured zone is unknown — never a guessed offset."""
    utc = value.astimezone(timezone.utc)
    try:
        local = value.astimezone(ZoneInfo(settings.account_deletion_notice_timezone))
    except (ZoneInfoNotFoundError, ValueError):
        return utc.strftime("%a %d %b %Y, %H:%M UTC")
    if local.utcoffset() == utc.utcoffset():
        return utc.strftime("%a %d %b %Y, %H:%M UTC")
    return f"{local.strftime('%a %d %b %Y, %H:%M %Z')} ({utc.strftime('%H:%M UTC')})"


# ---------------------------------------------------------------------------
# Info (what a user is told BEFORE deciding)
# ---------------------------------------------------------------------------
def info(settings: Settings) -> dict:
    return {
        "summary": (
            "Deleting your account permanently removes your Sendlo account and your access to it. It does not "
            "erase every record: reviews, customer feedback and business records collected through Sendlo are "
            "kept as historical records, along with records the law requires us to keep. Nobody gets access to "
            "them through your account, and a new account created later with the same email or phone does not "
            "either. The list below shows what is deleted and what is kept."
        ),
        "timeline": [
            "As soon as you submit, you are signed out everywhere and your account is locked. "
            "Automations stop.",
            "You can cancel for 7 days from the moment you submit. Cancelling restores your account.",
            "Sendlo reviews every request within 14 days. If no decision is made by then, the request is "
            "approved automatically.",
            "Approval never shortens your 7 days: deletion starts only after your cancellation period ends.",
            "A request can only be declined for a legal or security reason; you are told which.",
            "You are emailed when your request is received, approved or declined, when deletion starts, "
            "and when it is complete.",
        ],
        "cancellation_window_days": 7,
        "review_deadline_days": 14,
        "billing": (
            "Auto-renewing subscriptions are stopped when deletion starts. If a renewal would fall within "
            "14 days of your request, that subscription is cancelled right away so you are not charged — if you "
            "then cancel your deletion request, you will need to subscribe again. Refunds are not part of this "
            "process."
        ),
        "categories": [
            {"code": c.code, "label": c.label, "outcome": c.final_state, "note": c.note} for c in CATEGORIES
        ],
        "retention_notice": settings.account_deletion_retention_notice,
        "support_contact": settings.account_deletion_support_contact or None,
    }


# ---------------------------------------------------------------------------
# Progress (what has actually happened)
# ---------------------------------------------------------------------------
def render_progress(request: AccountDeletionRequest) -> list[dict]:
    """Per-category state for a request. Before deletion starts everything is
    `scheduled`; after, the worker's pushed states are shown (unknown →
    `pending`). A category is only `deleted` when the worker reported it."""
    if request.status in (DeletionRequestStatus.CANCELLED.value, DeletionRequestStatus.REJECTED.value):
        return []
    reported = {c.get("code"): c.get("state") for c in ((request.progress or {}).get("categories") or [])}
    rows = []
    for category in CATEGORIES:
        if request.status in (DeletionRequestStatus.PENDING.value, DeletionRequestStatus.APPROVED.value):
            state = "blocked" if category.final_state == "blocked" else "scheduled"
        else:
            state = reported.get(category.code) or "pending"
        rows.append({"code": category.code, "label": category.label, "state": state, "note": category.note})
    return rows


# ---------------------------------------------------------------------------
# Emails
# ---------------------------------------------------------------------------
def _status_line(settings: Settings) -> str:
    if settings.account_deletion_public_page_url:
        return f"Check the status or cancel here: {settings.account_deletion_public_page_url}"
    return "To check the status or cancel, use the account deletion page linked from the Sendlo app or website."


def _support_line(settings: Settings) -> str:
    contact = settings.account_deletion_support_contact
    return f"Questions? Contact {contact}." if contact else "Questions? Contact Sendlo support."


def render_email(event: str, request: AccountDeletionRequest, settings: Settings) -> tuple[str, str]:
    """(subject, body) for one notification. Contains deadlines and links,
    never codes, tokens or other people's data."""
    cancel_until = format_time(request.cancel_until, settings)
    deadline = format_time(request.deadline_at, settings)
    footer = f"\n\n{_status_line(settings)}\n{_support_line(settings)}"

    if event == "SUBMITTED":
        return (
            "We received your Sendlo account deletion request",
            "We received your request to delete your Sendlo account. You have been signed out and your account "
            "is locked.\n\n"
            f"You can cancel until {cancel_until}. After that, deletion can no longer be cancelled.\n"
            f"Sendlo will review your request by {deadline}; if there is no decision by then it is approved "
            "automatically. Deletion starts only after your cancellation period ends.\n\n"
            f"Billing: {info(settings)['billing']}\n\n{_RETAINED_SUMMARY}\n\n"
            f"{settings.account_deletion_retention_notice}" + footer,
        )
    if event == "APPROVED":
        return (
            "Your Sendlo account deletion request was approved",
            "Your account deletion request was approved. This does not shorten your cancellation period: "
            f"you can still cancel until {cancel_until}. Deletion will start after that time." + footer,
        )
    if event == "REJECTED":
        reason = _REJECTION_TEXT.get(request.rejection_reason_code or "", "a legal or security reason")
        action = (
            "\n\nAction required: please contact support to confirm your identity, then submit a new request."
            if request.rejection_reason_code == DeletionRejectionReason.REQUESTER_IDENTITY_NOT_VERIFIED.value
            else ""
        )
        return (
            "Your Sendlo account deletion request was declined",
            f"Your account deletion request was declined because of {reason}. Your account has been unlocked and "
            "nothing was deleted. You can sign in again." + action + footer,
        )
    if event == "CANCELLED":
        return (
            "Your Sendlo account deletion request was cancelled",
            "Your account deletion request was cancelled. Nothing was deleted and you can sign in again. If an "
            "auto-renewing subscription was stopped to protect you from a renewal charge, you will need to "
            "subscribe again." + footer,
        )
    if event == "DELETING":
        return (
            "Deletion of your Sendlo account has started",
            "Your cancellation period has ended and deletion of your Sendlo account has started. It can no "
            "longer be cancelled. Auto-renewing subscriptions are being stopped.\n\n"
            "We will email you when deletion is complete.\n\n"
            f"{_RETAINED_SUMMARY}\n\n"
            "Posts and review replies already published to Google remain on your Google Business Profile.\n\n"
            f"{settings.account_deletion_retention_notice}" + footer,
        )
    if event == "COMPLETED":
        return (
            "Your Sendlo account has been deleted",
            "Your Sendlo account has been deleted and your access has been removed. You can no longer sign in.\n\n"
            "This does not mean every record has been erased. "
            f"{_RETAINED_SUMMARY}\n\n"
            f"{settings.account_deletion_retention_notice}\n\n"
            "Content you published to Google or sent through Instagram or WhatsApp is not controlled by Sendlo."
            + f"\n\n{_support_line(settings)}",
        )
    raise ValueError(f"unknown notification event {event!r}")
