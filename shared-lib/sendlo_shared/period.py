"""Resolves a `period`/`date_from`/`date_to` query-param shape into a
concrete inclusive `DateRange`, plus the equal-length immediately-preceding
period for growth-percentage comparisons.

Originally analytics-service-only (`app/services/period.py`); promoted here
once payment-service and usage-service needed the exact same date-range
resolution for their own admin-facing summary endpoints (Super Admin
Control Plane project, Part J5) — three-plus independent copies of the same
~20 lines was the point at which "reuse, don't duplicate" stopped being
optional. Behavior is unchanged from the original; only the import path
moved.
"""

from dataclasses import dataclass
from datetime import date, timedelta


class InvalidPeriodError(ValueError):
    pass


@dataclass(frozen=True)
class DateRange:
    date_from: date
    date_to: date

    @property
    def days(self) -> int:
        return (self.date_to - self.date_from).days + 1

    def previous(self) -> "DateRange":
        """The immediately-preceding period of the same length — what
        `compare=true` measures growth against."""
        length = self.days
        return DateRange(
            date_from=self.date_from - timedelta(days=length),
            date_to=self.date_from - timedelta(days=1),
        )


def resolve_period(
    *,
    period: str = "last_7_days",
    date_from: date | None = None,
    date_to: date | None = None,
    today: date | None = None,
) -> DateRange:
    today = today or date.today()
    yesterday = today - timedelta(days=1)

    if period == "custom":
        if date_from is None or date_to is None:
            raise InvalidPeriodError("date_from and date_to are required when period=custom")
        if date_from > date_to:
            raise InvalidPeriodError("date_from must not be after date_to")
        return DateRange(date_from=date_from, date_to=date_to)
    if period == "today":
        return DateRange(today, today)
    if period == "yesterday":
        return DateRange(yesterday, yesterday)
    if period == "last_7_days":
        return DateRange(today - timedelta(days=6), today)
    if period == "last_30_days":
        return DateRange(today - timedelta(days=29), today)
    if period == "this_week":
        start = today - timedelta(days=today.weekday())
        return DateRange(start, today)
    if period == "last_week":
        this_week_start = today - timedelta(days=today.weekday())
        last_week_start = this_week_start - timedelta(days=7)
        return DateRange(last_week_start, this_week_start - timedelta(days=1))
    if period == "this_month":
        return DateRange(today.replace(day=1), today)
    if period == "last_month":
        first_of_this_month = today.replace(day=1)
        last_of_prev_month = first_of_this_month - timedelta(days=1)
        return DateRange(last_of_prev_month.replace(day=1), last_of_prev_month)

    raise InvalidPeriodError(f"Unknown period: {period!r}")
