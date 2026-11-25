"""`usage.purged_subjects` — the late-event guard for account deletion (H1,
2026-11-25; `sendlo_shared.purged_subjects`).

The `usage-service` deletion step records a one-way hash of the user id here
in the same transaction that deletes the user's periods and ledger rows.
`usage_event_consumer` refuses any event naming a purged subject, so
`automation.matched` / `dm.sent` / `public_reply.sent` events that arrive after
the purge (queued, in flight, or replayed from the dead-letter queue) can't
recreate usage rows for the deleted user.

`subject_hash` = `sha256("sendlo-purged-subject:v1:" + <user uuid>)` (hex),
the same format as `analytics.purged_subjects`: pseudonymous (recomputable from
the UUID), no email, phone, name or IP. Retention: no expiry — legal decision D1
(open), as for analytics. Removing a row re-opens the late-event gap.
"""

from datetime import datetime

from sqlalchemy import DateTime, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class PurgedSubject(Base):
    __tablename__ = "purged_subjects"

    subject_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    purged_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
