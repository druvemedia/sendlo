"""Task 16: the comparison rules of the analytics dashboard (audit section 9). Pure functions, no infrastructure."""

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from sendlo_shared.comparison import (
    compare_values, daily_trend, day_bounds, live_windows, metric_block, ratio_percent, resolve_comparison,
)
from sendlo_shared.period import DateRange, InvalidPeriodError, resolve_period

KOLKATA = ZoneInfo("Asia/Kolkata")
TODAY = date(2026, 12, 21)


def _dates(window: DateRange | None):
    return None if window is None else (window.date_from.isoformat(), window.date_to.isoformat())


@pytest.mark.parametrize(
    ("period", "current", "compared", "partial", "note"),
    [
        ("today", ("2026-12-21", "2026-12-21"), ("2026-12-20", "2026-12-20"), True, "same_time_yesterday"),
        ("yesterday", ("2026-12-20", "2026-12-20"), ("2026-12-19", "2026-12-19"), False, None),
        ("last_7_days", ("2026-12-15", "2026-12-21"), ("2026-12-08", "2026-12-14"), True, None),
        ("last_30_days", ("2026-11-22", "2026-12-21"), ("2026-10-23", "2026-11-21"), True, None),
        ("this_month", ("2026-12-01", "2026-12-21"), ("2026-11-01", "2026-11-21"), True, "month_to_date"),
        ("last_month", ("2026-11-01", "2026-11-30"), ("2026-10-01", "2026-10-31"), False, None),
    ],
)
def test_live_periods(period, current, compared, partial, note):
    result = resolve_comparison(period=period, today=TODAY)
    assert (_dates(result.current), _dates(result.compared)) == (current, compared)
    assert (result.partial, result.note) == (partial, note)


@pytest.mark.parametrize(
    ("period", "current", "compared", "note"),
    [
        ("today", ("2026-12-18", "2026-12-18"), ("2026-12-17", "2026-12-17"), "latest_available_day"),
        ("yesterday", ("2026-12-18", "2026-12-18"), ("2026-12-17", "2026-12-17"), "latest_available_day"),
        # Both sides lose the same three days, so the same weekdays are compared.
        ("last_7_days", ("2026-12-15", "2026-12-18"), ("2026-12-08", "2026-12-11"), "data_delay"),
        ("last_30_days", ("2026-11-22", "2026-12-18"), ("2026-10-23", "2026-11-18"), "data_delay"),
        ("this_month", ("2026-12-01", "2026-12-18"), ("2026-11-01", "2026-11-18"), "month_to_date"),
        ("last_month", ("2026-11-01", "2026-11-30"), ("2026-10-01", "2026-10-31"), None),
    ],
)
def test_delayed_data_shortens_both_sides(period, current, compared, note):
    result = resolve_comparison(period=period, today=TODAY, data_through=date(2026, 12, 18))
    assert (_dates(result.current), _dates(result.compared), result.note) == (current, compared, note)
    assert result.current.days == result.compared.days or period == "last_month"


def test_no_day_of_the_range_has_arrived():
    result = resolve_comparison(period="this_month", today=date(2026, 12, 2), data_through=date(2026, 11, 29))
    assert result.current is None and result.compared is None and result.partial


@pytest.mark.parametrize(
    ("today", "compared", "note"),
    [
        (date(2026, 3, 28), ("2026-02-01", "2026-02-28"), "month_to_date"),
        (date(2026, 3, 30), ("2026-02-01", "2026-02-28"), "shorter_previous_month"),
        (date(2024, 3, 29), ("2024-02-01", "2024-02-29"), "month_to_date"),
        (date(2026, 1, 5), ("2025-12-01", "2025-12-05"), "month_to_date"),
        # 28 February completes the month, so it is compared with all of January.
        (date(2026, 2, 28), ("2026-01-01", "2026-01-31"), "month_to_date"),
        (date(2026, 4, 30), ("2026-03-01", "2026-03-31"), "month_to_date"),
    ],
)
def test_month_boundaries(today, compared, note):
    result = resolve_comparison(period="this_month", today=today)
    assert (_dates(result.compared), result.note) == (compared, note)


def test_last_month_with_a_shorter_month_before_it():
    result = resolve_comparison(period="last_month", today=date(2026, 4, 10))
    assert _dates(result.compared) == ("2026-02-01", "2026-02-28")
    assert result.note == "shorter_previous_month"


def test_last_month_that_has_not_fully_arrived():
    result = resolve_comparison(period="last_month", today=date(2026, 12, 1), data_through=date(2026, 11, 28))
    assert _dates(result.current) == ("2026-11-01", "2026-11-28")
    assert _dates(result.compared) == ("2026-10-01", "2026-10-28")
    assert result.partial


def test_custom_range_and_year_over_year():
    custom = dict(period="custom", date_from=date(2026, 12, 1), date_to=date(2026, 12, 10), today=TODAY)
    assert _dates(resolve_comparison(**custom).compared) == ("2026-11-21", "2026-11-30")
    assert _dates(resolve_comparison(**custom, compare="year").compared) == ("2025-12-01", "2025-12-10")
    leap = resolve_comparison(period="yesterday", today=date(2024, 3, 1), compare="year")
    assert _dates(leap.compared) == ("2023-02-28", "2023-02-28")


@pytest.mark.parametrize(
    "bad",
    [
        dict(period="this_decade"),
        dict(period="custom"),
        dict(period="custom", date_from=date(2026, 12, 10), date_to=date(2026, 12, 1)),
        dict(period="custom", date_from=date(2026, 12, 10), date_to=date(2026, 12, 22)),
        dict(period="custom", date_from=date(2025, 12, 1), date_to=date(2026, 12, 2)),
        dict(period="today", compare="decade"),
    ],
)
def test_invalid_ranges_are_refused(bad):
    with pytest.raises(InvalidPeriodError):
        resolve_comparison(today=TODAY, **bad)


def test_existing_period_helper_is_unchanged():
    """Existing callers still get the equal-length period immediately before."""
    window = resolve_period(period="this_month", today=TODAY)
    assert _dates(window.previous()) == ("2026-11-10", "2026-11-30")


# --------------------------------------------------------------------------------------------- live windows
def test_a_day_in_progress_is_compared_up_to_the_same_time():
    now = datetime(2026, 12, 21, 4, 0, tzinfo=timezone.utc)  # 09:30 in Kolkata
    current, compared = live_windows(resolve_comparison(period="today", today=TODAY), now=now, zone=KOLKATA)
    assert current.start.isoformat() == "2026-12-21T00:00:00+05:30" and current.end == now
    assert compared.start.isoformat() == "2026-12-20T00:00:00+05:30"
    assert compared.end.isoformat() == "2026-12-20T09:30:00+05:30"


def test_a_finished_range_uses_whole_days():
    now = datetime(2026, 12, 21, 4, 0, tzinfo=timezone.utc)
    current, compared = live_windows(resolve_comparison(period="yesterday", today=TODAY), now=now, zone=KOLKATA)
    assert current.end - current.start == compared.end - compared.start == timedelta(days=1)


def test_a_shorter_previous_month_is_used_whole():
    now = datetime(2026, 3, 30, 4, 0, tzinfo=timezone.utc)
    comparison = resolve_comparison(period="this_month", today=date(2026, 3, 30))
    _, compared = live_windows(comparison, now=now, zone=KOLKATA)
    assert compared.end.isoformat() == "2026-03-01T00:00:00+05:30"


def test_a_day_with_a_clock_change_has_its_real_length():
    berlin = ZoneInfo("Europe/Berlin")
    day = day_bounds(DateRange(date(2026, 3, 29), date(2026, 3, 29)), berlin)
    assert day.end.astimezone(timezone.utc) - day.start.astimezone(timezone.utc) == timedelta(hours=23)


# --------------------------------------------------------------------------------------------------- changes
@pytest.mark.parametrize(
    ("current", "previous", "unit", "expected"),
    [
        (84, 70, "count", (14, 20.0, "up")),
        (70, 84, "count", (-14, -16.7, "down")),
        (5, 0, "count", (5, None, "new")),
        (0, 0, "count", (0, None, "no_change")),
        (7, 7, "count", (0, 0.0, "no_change")),
        (0, 7, "count", (-7, -100.0, "down")),
        (5, None, "count", (None, None, "not_enough_history")),
        (None, 5, "count", (None, None, "unavailable")),
        (92.5, 90.0, "percent", (2.5, None, "up")),
        (10.0, 0.0, "percent", (10, None, "up")),
        (4.6, 4.7, "rating", (-0.1, None, "down")),
        (90, 120, "minutes", (-30, None, "down")),
    ],
)
def test_changes(current, previous, unit, expected):
    change = compare_values(current, previous, unit=unit)
    assert (change.difference, change.change_pct, change.change_state) == expected


def test_rate_of_nothing_is_unknown():
    assert ratio_percent(0, 0) is None
    assert ratio_percent(1, 3) == 33.3


# --------------------------------------------------------------------------------------------- response shape
def test_trend_keeps_unknown_days_apart_from_zero():
    window = DateRange(date(2026, 12, 1), date(2026, 12, 3))
    values = {date(2026, 12, 1): 0, date(2026, 12, 3): 4}
    assert [p.value for p in daily_trend(window, values, missing=None)] == [0, None, 4]
    assert [p.value for p in daily_trend(window, values, missing=0)] == [0, 0, 4]
    assert daily_trend(None, values, missing=None) == []


@pytest.mark.parametrize("state", ["not_reported", "not_connected", "reconnect_required", "not_synced_yet", "unavailable"])
def test_a_block_without_data_never_carries_numbers(state):
    comparison = resolve_comparison(period="last_7_days", today=TODAY)
    trend = daily_trend(comparison.current, {}, missing=0)
    block = metric_block("calls", source="google", comparison=comparison, current=0, previous=3, state=state, trend=trend)
    assert block.state == state
    assert (block.current, block.previous, block.difference, block.change_pct) == (None, None, None, None)
    assert block.change_state == "unavailable" and block.trend == []


def test_block_without_a_value_is_unavailable_not_zero():
    block = metric_block("calls", source="google", comparison=None, current=None, previous=None)
    assert block.state == "unavailable" and block.current is None


def test_block_json():
    comparison = resolve_comparison(period="this_month", today=TODAY, data_through=date(2026, 12, 18))
    block = metric_block(
        "call_clicks", source="google", comparison=comparison, current=84, previous=70, data_through=date(2026, 12, 18)
    )
    body = block.model_dump(mode="json", by_alias=True)
    assert body["period"] == {"from": "2026-12-01", "to": "2026-12-18", "partial": True}
    assert body["compared"] == {"from": "2026-11-01", "to": "2026-11-18", "partial": False}
    assert (body["current"], body["difference"], body["change_pct"], body["change_state"]) == (84, 14, 20.0, "up")
    assert body["note"] == "month_to_date"
