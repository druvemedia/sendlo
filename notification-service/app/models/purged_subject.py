"""`notification.purged_subjects` — the late-event guard for account deletion
(H1 / M-1, 2026-11-25; `sendlo_shared.purged_subjects`).

The account deletion's `notification-service` step records a one-way hash of
the user id here in the same transaction that deletes the user's in-app
notifications, deliveries, device tokens and preferences. Nothing may create a
notification row for that id afterwards:

- the rules engine (`RulesEngineService._dispatch_channel_for_recipient`, the
  ONE place a `notification_deliveries` row is created — event, scheduled-check
  and campaign triggered alike) refuses a purged recipient;
- the dispatcher (`DeliveryDispatchService._dispatch_one`) refuses one too, so
  a delivery loaded just before the purge can't write an in-app row after it.

This matters because events keep arriving after the step: the deletion's own
`payment-service:subscription-cancel` step runs AFTER this one and publishes
`subscription.cancelled`; payments captured from a checkout already open in
the browser publish `payment.succeeded`; and anything queued, retried or
replayed from the dead-letter queue arrives late. The 24-hour restriction
tombstone isn't enough — a delayed event can arrive after it expires.

`subject_hash` = `sha256("sendlo-purged-subject:v1:" + <user uuid>)` (hex), the
same format as `analytics.purged_subjects` / `usage.purged_subjects`:
pseudonymous (recomputable from the UUID), no email, phone, name or IP. A
re-registered person gets a NEW user id (D6), so a new hash: their
notifications are unaffected. Retention: no expiry — legal decision D1 (open),
as for analytics and usage. Removing a row re-opens the late-event gap.
"""

from datetime import datetime

from sqlalchemy import DateTime, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class PurgedSubject(Base):
    __tablename__ = "purged_subjects"

    subject_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    purged_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
