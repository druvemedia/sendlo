"""Calendar-based billing-period arithmetic, shared by anything that needs
to compute "when does this billing period end" without a live payment
provider driving it (i.e. a MANUAL-renewal subscription, where Sendlo
computes `current_period_end` itself instead of reading it from a webhook).

Deliberately calendar-based (`+1 month`/`+1 year`), not a fixed 30/365-day
offset, so a MANUAL subscription's billing dates behave the same way an
AUTO (Razorpay-driven) subscription's own cycles do for the same plan.
Takes a plain string, not a service's own `BillingInterval` enum — this
lives in shared-lib, which must not depend on any one service's models.
"""

import calendar
from datetime import datetime
from typing import Literal

BillingPeriod = Literal["MONTHLY", "YEARLY"]


def add_billing_period(dt: datetime, *, interval: BillingPeriod) -> datetime:
    """`dt` + one calendar month or year. Clamps the day-of-month to the
    target month's actual length (e.g. Jan 31 + 1 month -> Feb 28/29, not
    an overflow into March) rather than raising on an invalid date.
    """
    if interval == "YEARLY":
        year, month = dt.year + 1, dt.month
    elif interval == "MONTHLY":
        month = dt.month + 1
        year = dt.year + (month - 1) // 12
        month = ((month - 1) % 12) + 1
    else:
        raise ValueError(f"Unsupported billing interval: {interval!r}")

    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)
