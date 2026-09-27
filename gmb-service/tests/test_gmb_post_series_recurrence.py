"""GMB-10G: the pure recurrence engine (`app.services.series_recurrence`) — no
database, no network, no host-clock dependence."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from app.services.series_recurrence import (
    MAX_OCCURRENCES,
    RecurrencePattern,
    dates_between,
    final_date,
    local_today,
    matches,
    resolve_occurrence,
    slots_before,
    validate_pattern,
    weekday_labels,
    weekday_numbers,
)
from sendlo_shared.exceptions import ValidationException


def _p(**kw):
    base = dict(frequency_unit="DAY", interval=1, weekdays=(), local_time="09:00", time_zone="UTC", start_date=date(2026, 1, 1))
    base.update(kw)
    return RecurrencePattern(**base)


# ------------------------------------------------------------------------ daily
def test_daily_is_every_local_calendar_date():
    p = _p(start_date=date(2026, 3, 1))
    got = dates_between(p, date(2026, 3, 1), date(2026, 3, 10))
    assert got == [date(2026, 3, 1) + timedelta(days=i) for i in range(10)]


def test_daily_before_start_date_never_matches():
    p = _p(start_date=date(2026, 3, 5))
    assert dates_between(p, date(2026, 3, 1), date(2026, 3, 4)) == []
    assert not matches(p, date(2026, 3, 4))
    assert matches(p, date(2026, 3, 5))


# ------------------------------------------------------------------ alternate days
def test_alternate_days_every_two_calendar_days():
    p = _p(interval=2, start_date=date(2026, 3, 1))
    got = dates_between(p, date(2026, 3, 1), date(2026, 3, 14))
    assert got == [date(2026, 3, 1), date(2026, 3, 3), date(2026, 3, 5), date(2026, 3, 7), date(2026, 3, 9), date(2026, 3, 11), date(2026, 3, 13)]


def test_alternate_days_local_clock_time_is_stable_across_dst():
    """Local-DATE arithmetic: the slot count across a DST boundary is exactly what
    calendar-day counting predicts, regardless of the zone's DST transitions."""
    p = RecurrencePattern("DAY", 2, (), "09:00", "America/New_York", date(2026, 3, 1))
    got = dates_between(p, date(2026, 3, 1), date(2026, 3, 15))  # crosses the 2026-03-08 spring-forward
    assert got == [date(2026, 3, 1) + timedelta(days=2 * i) for i in range(8)]
    for d in got:
        assert resolve_occurrence(p.local_time, p.time_zone, d).local.endswith("T09:00")


@pytest.mark.parametrize("n", [3, 7, 30])
def test_custom_day_intervals(n):
    p = _p(interval=n, start_date=date(2026, 1, 1))
    got = dates_between(p, date(2026, 1, 1), date(2026, 1, 1) + timedelta(days=n * 5))
    assert got == [date(2026, 1, 1) + timedelta(days=n * i) for i in range(6)]


# -------------------------------------------------------------------------- weekdays
def test_specific_weekdays_multiple_per_week():
    p = _p(frequency_unit="WEEK", interval=1, weekdays=weekday_numbers(["MON", "WED", "FRI"]), start_date=date(2026, 3, 2))  # Monday
    got = dates_between(p, date(2026, 3, 2), date(2026, 3, 15))
    assert [d.strftime("%a") for d in got] == ["Mon", "Wed", "Fri", "Mon", "Wed", "Fri"]
    assert weekday_labels([0, 2, 4]) == ["MON", "WED", "FRI"]


def test_weekday_before_the_starting_weeks_own_start_date_is_skipped():
    """start_date on a Wednesday, weekdays MON+WED+FRI: that week's Monday is
    BEFORE start_date and must not produce a slot."""
    p = _p(frequency_unit="WEEK", interval=1, weekdays=weekday_numbers(["MON", "WED", "FRI"]), start_date=date(2026, 3, 4))  # Wednesday
    got = dates_between(p, date(2026, 3, 1), date(2026, 3, 8))
    assert got == [date(2026, 3, 4), date(2026, 3, 6)]  # Wed, Fri — not Mon 3/2


def test_custom_week_interval_every_other_week():
    p = _p(frequency_unit="WEEK", interval=2, weekdays=weekday_numbers(["TUE"]), start_date=date(2026, 3, 2))
    got = dates_between(p, date(2026, 3, 2), date(2026, 4, 30))
    tuesdays = [date(2026, 3, 3) + timedelta(weeks=2 * i) for i in range(5)]
    assert got == tuesdays


@pytest.mark.parametrize("interval", [1, 2, 3, 4])
def test_week_intervals_up_to_max(interval):
    p = _p(frequency_unit="WEEK", interval=interval, weekdays=(0,), start_date=date(2026, 1, 5))  # a Monday
    got = dates_between(p, date(2026, 1, 5), date(2026, 1, 5) + timedelta(weeks=interval * 4))
    assert got == [date(2026, 1, 5) + timedelta(weeks=interval * i) for i in range(5)]


# --------------------------------------------------------------------- end conditions
def test_end_date_is_inclusive():
    p = _p(start_date=date(2026, 3, 1), end_date=date(2026, 3, 5))
    got = dates_between(p, date(2026, 1, 1), date(2026, 12, 31))
    assert got == [date(2026, 3, 1) + timedelta(days=i) for i in range(5)]


def test_max_occurrences_counts_slots_not_calendar_days():
    p = _p(frequency_unit="WEEK", interval=1, weekdays=weekday_numbers(["MON", "THU"]), start_date=date(2026, 3, 2), max_occurrences=5)
    got = dates_between(p, date(2026, 1, 1), date(2026, 12, 31))
    assert len(got) == 5
    assert final_date(p) == got[-1]


def test_end_date_and_max_occurrences_are_mutually_exclusive():
    with pytest.raises(ValidationException):
        validate_pattern(_p(end_date=date(2026, 3, 5), max_occurrences=5))


def test_max_occurrences_upper_bound_is_366():
    validate_pattern(_p(max_occurrences=MAX_OCCURRENCES))
    with pytest.raises(ValidationException):
        validate_pattern(_p(max_occurrences=MAX_OCCURRENCES + 1))
    with pytest.raises(ValidationException):
        validate_pattern(_p(max_occurrences=0))


def test_unbounded_series_has_no_final_date():
    assert final_date(_p()) is None


# ------------------------------------------------------------------------ validation
def test_day_interval_bounds():
    validate_pattern(_p(interval=1))
    validate_pattern(_p(interval=30))
    with pytest.raises(ValidationException):
        validate_pattern(_p(interval=0))
    with pytest.raises(ValidationException):
        validate_pattern(_p(interval=31))


def test_week_requires_at_least_one_weekday():
    with pytest.raises(ValidationException):
        validate_pattern(_p(frequency_unit="WEEK", interval=1, weekdays=()))


def test_day_frequency_rejects_weekdays():
    with pytest.raises(ValidationException):
        validate_pattern(_p(frequency_unit="DAY", weekdays=(0,)))


def test_week_interval_bounds():
    validate_pattern(_p(frequency_unit="WEEK", interval=4, weekdays=(0,)))
    with pytest.raises(ValidationException):
        validate_pattern(_p(frequency_unit="WEEK", interval=5, weekdays=(0,)))


def test_unknown_frequency_unit_is_rejected():
    with pytest.raises(ValidationException):
        validate_pattern(_p(frequency_unit="MONTH"))


def test_end_date_before_start_date_is_rejected():
    with pytest.raises(ValidationException):
        validate_pattern(_p(start_date=date(2026, 3, 5), end_date=date(2026, 3, 1)))


def test_start_date_must_not_be_in_the_past():
    validate_pattern(_p(start_date=date(2026, 3, 1)), today=date(2026, 3, 1))
    with pytest.raises(ValidationException):
        validate_pattern(_p(start_date=date(2026, 3, 1)), today=date(2026, 3, 2))


def test_weekday_names_are_validated():
    assert weekday_numbers(["MON", "SUN"]) == (0, 6)
    with pytest.raises(ValidationException):
        weekday_numbers(["MONDAY"])


# --------------------------------------------------------------- occurrence identity
def test_occurrence_identity_is_the_local_date_only():
    """No UTC time anywhere in the identity: two patterns with the SAME dates but
    different local times/zones produce the same date sequence."""
    p1 = _p(local_time="09:00", time_zone="UTC")
    p2 = _p(local_time="23:45", time_zone="Asia/Kolkata")
    assert dates_between(p1, date(2026, 1, 1), date(2026, 1, 10)) == dates_between(p2, date(2026, 1, 1), date(2026, 1, 10))


def test_dates_between_is_deterministic_and_no_host_time():
    p = _p(frequency_unit="WEEK", interval=3, weekdays=weekday_numbers(["TUE", "SAT"]), start_date=date(2025, 6, 15))
    a = dates_between(p, date(2025, 1, 1), date(2027, 1, 1))
    b = dates_between(p, date(2025, 1, 1), date(2027, 1, 1))
    assert a == b and len(a) > 0


def test_slots_before_matches_actual_count():
    p = _p(frequency_unit="WEEK", interval=2, weekdays=weekday_numbers(["MON", "FRI"]), start_date=date(2026, 3, 2))
    all_slots = dates_between(p, p.start_date, p.start_date + timedelta(days=200))
    for i, d in enumerate(all_slots):
        assert slots_before(p, d) == i


# ------------------------------------------------------------------------------ DST
def test_spring_forward_gap_shifts_forward_and_flags_dst_adjusted():
    r = resolve_occurrence("02:30", "America/New_York", date(2026, 3, 8))  # clocks jump 02:00 -> 03:00
    assert r.local == "2026-03-08T03:30" and r.dst_adjusted is True and r.ambiguous is False
    assert r.utc_offset == "-04:00"


def test_fall_back_overlap_resolves_to_the_first_occurrence():
    r = resolve_occurrence("01:30", "America/New_York", date(2026, 11, 1))
    assert r.ambiguous is True and r.dst_adjusted is False
    assert r.utc_offset == "-04:00"  # the EARLIER (EDT) instant, not the later EST one


def test_ordinary_local_times_are_unaffected():
    r = resolve_occurrence("09:00", "America/New_York", date(2026, 6, 15))
    assert r.local == "2026-06-15T09:00" and not r.dst_adjusted and not r.ambiguous


def test_local_today_uses_the_series_zone_not_utc():
    import datetime as dt

    now_utc = dt.datetime(2026, 3, 1, 2, 0, tzinfo=dt.timezone.utc)  # 2026-02-28 21:00 in New York
    assert local_today(now_utc, "America/New_York") == date(2026, 2, 28)
    assert local_today(now_utc, "UTC") == date(2026, 3, 1)


# --------------------------------------------------------------------- anchor / parity
def test_pause_resume_preserves_anchor_parity():
    """Recomputing from a later local date never shifts which dates are slots —
    the same closed-form arithmetic anchored at start_date, not a running cursor."""
    p = _p(frequency_unit="WEEK", interval=2, weekdays=weekday_numbers(["WED"]), start_date=date(2026, 1, 7))  # Wed
    full = dates_between(p, p.start_date, p.start_date + timedelta(days=180))
    later = dates_between(p, date(2026, 4, 1), p.start_date + timedelta(days=180))
    assert later == [d for d in full if d >= date(2026, 4, 1)]
