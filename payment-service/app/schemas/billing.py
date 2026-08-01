from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from app.schemas.plan import PlanResponse


class BillingStatusResponse(BaseModel):
    """`GET /billing/status` — the single call a frontend needs right after
    login to decide what to show. Never 404s: a Free user (no non-terminal
    Subscription row) gets `subscription_status: "NONE"`, `plan: null`.

    No `can_use_platform` field — billing does not gate platform access
    anywhere in the product today (`EntitlementChangedEvent` has zero
    consumers), and a field whose value is always `true` would invite the
    frontend to build against enforcement that doesn't exist.
    """

    payment_pending: bool
    subscription_status: str
    renewal_mode: str | None
    next_billing: datetime | None
    plan: PlanResponse | None


class BillingHealthResponse(BaseModel):
    """`GET /billing/health` — operational visibility, not for creators.
    "Worker status" is inferred, not a direct process check (this API
    process has no way to ask a separate container container whether it's
    alive) — a dead-man's-switch: if the oldest thing that worker should
    have handled by now is suspiciously old, the worker is probably stuck
    or down, not just "hasn't gotten to it yet".

    `oldest_pending_webhook_event_seconds` covers both "webhook" and
    "outbox" in one number — unlike a multi-hop pipeline, payment-service's
    `webhook_events` table IS the outbox; there's no separate incoming
    queue to report a second age for.
    """

    outbox_worker_status: Literal["healthy", "stale", "idle"]
    subscription_worker_status: Literal["healthy", "stale"]
    oldest_pending_webhook_event_seconds: float | None
    failed_webhook_events: int
    razorpay_reachable: bool
