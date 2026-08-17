"""Unit tests for `resolve_period` — every named period plus the custom/
invalid paths. Promoted from analytics-service (Super Admin Control Plane
project, Part J5) once payment-service and usage-service needed the same
date-range resolution; this is now the canonical test coverage for the
shared implementation, with analytics-service's own copy (`tests/
test_period.py`) kept as a regression proof that its behavior didn't change
when the import path moved."""

from datetime import date, timedelta

import pytest

from sendlo_shared.period import InvalidPeriodError, resolve_period

_TODAY = date(2026, 8, 11)  # a Tuesday


def test_today():
    r = resolve_period(period="today", today=_TODAY)
    assert r.date_from == r.date_to == _TODAY


def test_yesterday():
    r = resolve_period(period="yesterday", today=_TODAY)
    assert r.date_from == r.date_to == date(2026, 8, 10)


def test_last_7_days_is_inclusive_of_today():
    r = resolve_period(period="last_7_days", today=_TODAY)
    assert r.date_from == date(2026, 8, 5)
    assert r.date_to == _TODAY
    assert r.days == 7


def test_last_30_days():
    r = resolve_period(period="last_30_days", today=_TODAY)
    assert r.days == 30
    assert r.date_to == _TODAY


def test_this_week_starts_monday():
    r = resolve_period(period="this_week", today=_TODAY)
    assert r.date_from == date(2026, 8, 10)  # Monday
    assert r.date_to == _TODAY


def test_last_week():
    r = resolve_period(period="last_week", today=_TODAY)
    assert r.date_from == date(2026, 8, 3)
    assert r.date_to == date(2026, 8, 9)


def test_this_month():
    r = resolve_period(period="this_month", today=_TODAY)
    assert r.date_from == date(2026, 8, 1)
    assert r.date_to == _TODAY


def test_last_month():
    r = resolve_period(period="last_month", today=_TODAY)
    assert r.date_from == date(2026, 7, 1)
    assert r.date_to == date(2026, 7, 31)


def test_custom_requires_both_dates():
    with pytest.raises(InvalidPeriodError):
        resolve_period(period="custom", date_from=date(2026, 1, 1), today=_TODAY)


def test_custom_rejects_reversed_range():
    with pytest.raises(InvalidPeriodError):
        resolve_period(period="custom", date_from=date(2026, 8, 10), date_to=date(2026, 8, 1), today=_TODAY)


def test_custom_valid():
    r = resolve_period(period="custom", date_from=date(2026, 1, 1), date_to=date(2026, 1, 31), today=_TODAY)
    assert r.date_from == date(2026, 1, 1)
    assert r.date_to == date(2026, 1, 31)


def test_unknown_period_raises():
    with pytest.raises(InvalidPeriodError):
        resolve_period(period="not_a_real_period", today=_TODAY)


def test_previous_period_is_equal_length_immediately_before():
    r = resolve_period(period="last_7_days", today=_TODAY)
    prev = r.previous()
    assert prev.days == 7
    assert prev.date_to == r.date_from - timedelta(days=1)
