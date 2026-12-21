"""Period comparison rules shared by every service that reports business analytics (Task 16).

`sendlo_shared.period` keeps its behaviour for its existing callers; this module adds what the analytics dashboard
needs on top of it:

  * fair windows: a month in progress is compared with the same days of the previous month, a day in progress with the
    day before up to the same time, and data that arrives late (Google, daily aggregates) is cut off at the last day
    that is really available, on both sides (`resolve_comparison`, `live_windows`);
  * honest changes: 0 -> 5 is "new" and has no percentage, 0 -> 0 is "no change", and a missing previous period is "not
    enough history", never 0 (`compare_values`);
  * one response shape, in which a number is present only when it is real (`MetricBlock`).

Nothing here reads a clock, a database or another service. Callers pass `today` in the time zone they report in.
"""

from __future__ import annotations

from calendar import monthrange
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from sendlo_shared.period import DateRange, InvalidPeriodError, resolve_period

AnalyticsPeriod = Literal["today", "yesterday", "last_7_days", "last_30_days", "this_month", "last_month", "custom"]
CompareWith = Literal["previous", "year"]
MetricState = Literal[
    "ok", "partial", "not_reported", "not_connected", "reconnect_required", "not_synced_yet", "unavailable"
]
ChangeState = Literal["up", "down", "no_change", "new", "not_enough_history", "unavailable"]
#: count: change in percent. percent: change in points. Others (rating, minutes): absolute change only.
MetricUnit = Literal["count", "percent", "rating", "minutes"]
#: Why the compared window is not simply "the same length just before".
ComparisonNote = Literal[
    "same_time_yesterday", "latest_available_day", "month_to_date", "shorter_previous_month", "data_delay"
]

#: The longest range one request may ask for.
MAX_RANGE_DAYS = 366


@dataclass(frozen=True)
class Comparison:
    """`current` is None when no part of the requested range has data yet (see `data_through`)."""

    period: str
    requested: DateRange
    current: DateRange | None
    compared: DateRange | None
    #: The requested range isn't complete: it is still in progress, or its last days haven't arrived.
    partial: bool = False
    note: ComparisonNote | None = None


def _shift_months(day: date, months: int) -> date:
    index = day.year * 12 + day.month - 1 + months
    year, month = divmod(index, 12)
    return date(year, month + 1, min(day.day, monthrange(year, month + 1)[1]))


def _is_whole_month(window: DateRange) -> bool:
    return window.date_from.day == 1 and window.date_to == window.date_from.replace(
        day=monthrange(window.date_from.year, window.date_from.month)[1]
    )


def resolve_comparison(
    *,
    period: str,
    today: date,
    date_from: date | None = None,
    date_to: date | None = None,
    compare: str = "previous",
    data_through: date | None = None,
    max_days: int = MAX_RANGE_DAYS,
) -> Comparison:
    """Which dates to show and which to compare them with.

    `data_through` is the last day the source has complete data for; None means the source is live (up to now).
    Raises `InvalidPeriodError` for an unknown period, a reversed, future or too long range.
    """
    if compare not in ("previous", "year"):
        raise InvalidPeriodError(f"Unknown comparison: {compare!r}")
    requested = resolve_period(period=period, date_from=date_from, date_to=date_to, today=today)
    if requested.date_to > today:
        raise InvalidPeriodError("date_to must not be in the future")
    if requested.days > max_days:
        raise InvalidPeriodError(f"The range must not be longer than {max_days} days")

    current = requested
    note: ComparisonNote | None = None
    delayed = data_through is not None and data_through < requested.date_to
    if delayed:
        assert data_through is not None
        if requested.days == 1:
            # A single day that hasn't arrived yet: the latest one that has.
            current, note = DateRange(data_through, data_through), "latest_available_day"
        elif data_through < requested.date_from:
            return Comparison(period, requested, None, None, partial=True, note="data_delay")
        else:
            current, note = DateRange(requested.date_from, data_through), "data_delay"
    partial = delayed or current.date_to == today

    if compare == "year":
        # The shift is by calendar date, so 29 February is compared with 28 February.
        compared = DateRange(_shift_months(current.date_from, -12), _shift_months(current.date_to, -12))
        return Comparison(period, requested, current, compared, partial, note)

    if period == "this_month":
        previous_first = _shift_months(current.date_from, -1)
        previous_length = monthrange(previous_first.year, previous_first.month)[1]
        whole = _is_whole_month(current)
        end = previous_length if whole else min(current.date_to.day, previous_length)
        note = "shorter_previous_month" if current.date_to.day > previous_length else "month_to_date"
        return Comparison(
            period, requested, current, DateRange(previous_first, previous_first.replace(day=end)), partial, note
        )
    if period == "last_month" and _is_whole_month(current):
        previous_first = _shift_months(current.date_from, -1)
        previous_length = monthrange(previous_first.year, previous_first.month)[1]
        return Comparison(
            period, requested, current, DateRange(previous_first, previous_first.replace(day=previous_length)), partial,
            "shorter_previous_month" if previous_length < current.days else None,
        )
    # Everything else moves back by the REQUESTED length, so both sides lose the same days when data is late and a
    # week is compared with the same weekdays.
    if period == "last_month":
        compared_from = _shift_months(current.date_from, -1)
        previous_last = _shift_months(requested.date_to, -1)
        compared = DateRange(compared_from, min(compared_from + timedelta(days=current.days - 1), previous_last))
    else:
        shift = timedelta(days=1 if note == "latest_available_day" else requested.days)
        compared = DateRange(current.date_from - shift, current.date_to - shift)
    if period == "today" and data_through is None:
        note = "same_time_yesterday"
    return Comparison(period, requested, current, compared, partial, note)


@dataclass(frozen=True)
class Instants:
    """A half-open interval [start, end)."""

    start: datetime
    end: datetime


def day_bounds(window: DateRange, zone: ZoneInfo) -> Instants:
    """The instants a range of local days covers. Built from local midnights, so a day with a clock change is right."""
    return Instants(
        datetime.combine(window.date_from, time.min, zone),
        datetime.combine(window.date_to + timedelta(days=1), time.min, zone),
    )


def live_windows(comparison: Comparison, *, now: datetime, zone: ZoneInfo) -> tuple[Instants, Instants | None]:
    """For data that is recorded as it happens. If the current range includes the day in progress, the compared range
    also stops at that time of its last day, unless it is a shorter month that is used whole."""
    if comparison.current is None:
        raise ValueError("live data always has a current range")
    local_now = now.astimezone(zone)
    current = day_bounds(comparison.current, zone)
    if comparison.compared is None:
        return Instants(current.start, min(current.end, local_now)), None
    compared = day_bounds(comparison.compared, zone)
    if comparison.current.date_to == local_now.date():
        current = Instants(current.start, local_now)
        if comparison.note != "shorter_previous_month":
            same_time = datetime.combine(comparison.compared.date_to, local_now.timetz().replace(tzinfo=None), zone)
            compared = Instants(compared.start, min(compared.end, same_time))
    return current, compared


@dataclass(frozen=True)
class Change:
    difference: float | None
    change_pct: float | None
    change_state: ChangeState


def _tidy(value: float) -> float | int:
    rounded = round(value, 2)
    return int(rounded) if float(rounded).is_integer() else rounded


def compare_values(current: float | None, previous: float | None, *, unit: MetricUnit = "count") -> Change:
    """The change from `previous` to `current`. A percentage is given only for counts and only when `previous` isn't
    0; for a rate `difference` is in percentage points."""
    if current is None:
        return Change(None, None, "unavailable")
    if previous is None:
        return Change(None, None, "not_enough_history")
    difference = _tidy(current - previous)
    if difference == 0:
        return Change(0, 0.0 if unit == "count" and previous else None, "no_change")
    if unit == "count" and previous == 0:
        return Change(difference, None, "new")
    pct = round((current - previous) / abs(previous) * 100, 1) if unit == "count" else None
    return Change(difference, pct, "up" if difference > 0 else "down")


# ------------------------------------------------------------------------------------------------- response shape
class PeriodOut(BaseModel):
    date_from: date = Field(serialization_alias="from")
    date_to: date = Field(serialization_alias="to")
    partial: bool = Field(default=False, description="The range is in progress or its last days haven't arrived yet.")


class TrendPoint(BaseModel):
    date: date
    value: float | int | None = Field(description="null: no value is known for this day. It does not mean 0.")


class MetricBlock(BaseModel):
    metric: str
    source: str = Field(description="Who measured it: google, sendlo or instagram.")
    unit: MetricUnit = "count"
    state: MetricState
    current: float | int | None = Field(default=None, description="A number only when state is ok or partial.")
    previous: float | int | None = None
    difference: float | int | None = None
    change_pct: float | None = None
    change_state: ChangeState = "unavailable"
    period: PeriodOut | None = None
    compared: PeriodOut | None = None
    note: str | None = Field(default=None, description="How the compared dates were chosen, when it isn't obvious.")
    data_through: date | None = None
    synced_at: datetime | None = None
    trend: list[TrendPoint] = []
    compared_trend: list[TrendPoint] = []


def daily_trend(window: DateRange | None, values: Mapping[date, float | int | None], *, missing: int | None) -> list[TrendPoint]:
    """One point per day. `missing` is the value of a day that isn't in `values`: 0 for events Sendlo records itself
    (no event means none happened), None for data someone else reports (not reported means not known)."""
    if window is None:
        return []
    days = (window.date_from + timedelta(days=i) for i in range(window.days))
    return [TrendPoint(date=day, value=values.get(day, missing)) for day in days]


def metric_block(
    metric: str,
    *,
    source: str,
    comparison: Comparison | None,
    current: float | None,
    previous: float | None,
    state: MetricState = "ok",
    unit: MetricUnit = "count",
    data_through: date | None = None,
    synced_at: datetime | None = None,
    trend: list[TrendPoint] | None = None,
    compared_trend: list[TrendPoint] | None = None,
) -> MetricBlock:
    """Builds a block that can't show a number it doesn't have: with any other state than ok or partial, `current`,
    `previous` and the change are empty, whatever was passed."""
    if state in ("ok", "partial") and current is None:
        state = "unavailable"
    has_value = state in ("ok", "partial")
    current = _tidy(current) if has_value and current is not None else None
    previous = _tidy(previous) if has_value and previous is not None else None
    change = compare_values(current, previous, unit=unit)
    window = comparison.current if comparison else None
    compared = comparison.compared if comparison else None
    return MetricBlock(
        metric=metric, source=source, unit=unit, state=state, current=current, previous=previous,
        difference=change.difference, change_pct=change.change_pct, change_state=change.change_state,
        period=PeriodOut(date_from=window.date_from, date_to=window.date_to, partial=comparison.partial)
        if comparison and window else None,
        compared=PeriodOut(date_from=compared.date_from, date_to=compared.date_to) if compared else None,
        note=comparison.note if comparison else None,
        data_through=data_through, synced_at=synced_at,
        trend=(trend or []) if has_value else [], compared_trend=(compared_trend or []) if has_value else [],
    )


def ratio_percent(part: float, whole: float) -> float | None:
    """A rate in percent, or None when there is nothing to take a rate of."""
    return round(part / whole * 100, 1) if whole else None
