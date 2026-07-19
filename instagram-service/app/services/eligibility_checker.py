"""Enforces Meta's messaging-window policy: a business can generally only
free-form message a user within a bounded window of that user's own
interaction (here, their triggering comment) — outside it, Meta is expected
to reject or otherwise restrict the send.

Re-checked at every send *attempt* (not just once when the delivery row is
created) — a `MessageDelivery` can sit PENDING for a while under rate-limit
backoff, and may have fallen outside the window by the time it's retried.
"""

from datetime import datetime, timedelta, timezone


class EligibilityChecker:
    def __init__(self, *, messaging_window_hours: int) -> None:
        self._window = timedelta(hours=messaging_window_hours)

    def is_eligible(self, *, comment_created_at: datetime) -> bool:
        return datetime.now(timezone.utc) - comment_created_at <= self._window
