"""`analytics.purged_subjects` — the late-event guard for account deletion
(Sendlo V1.1; docs/audits/ACCOUNT_DELETION_RELEASE_READINESS.md §8).

When the account-deletion saga purges a user from analytics, it also
records a one-way hash of that user's id here. Every write path into
`raw_events` refuses an event that names a purged subject, so events that
arrive AFTER the purge (still queued in RabbitMQ, published by a later
saga step, or replayed from a dead-letter queue at any time) cannot
silently recreate personal data for the deleted user.

`subject_hash` is `sha256("sendlo-purged-subject:v1:" + <user uuid>)`
(hex). It is pseudonymous, NOT anonymous: anyone who already holds the
user's UUID can recompute it, and the UUID itself survives in records
retained under product decision D6 (review, GMB and billing rows). It
contains no email, phone, name or IP address.

Retention: the row has no expiry. How long it may be kept is legal decision
D1 (open); no period is invented here. Removing a row re-opens the late-
event gap for that user.
"""

from datetime import datetime

from sqlalchemy import DateTime, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class PurgedSubject(Base):
    __tablename__ = "purged_subjects"

    subject_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    purged_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
