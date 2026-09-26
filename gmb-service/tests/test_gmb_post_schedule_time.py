"""GMB-10F: local wall time + IANA zone -> one unambiguous UTC instant (pure)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.schemas.business_context import BusinessContextUpsertRequest
from app.services.schedule_time import (
    local_string,
    resolve_local_time,
    utc_offset_at,
    validate_time_zone,
)
from sendlo_shared.exceptions import ValidationException


def _utc(*args) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


def test_utc_zone_is_identity():
    r = resolve_local_time("2026-10-05T14:30", "UTC")
    assert r.instant_utc == _utc(2026, 10, 5, 14, 30) and r.utc_offset == "+00:00" and not r.ambiguous


def test_positive_offset_half_hour_zone():
    r = resolve_local_time("2026-10-05T14:30", "Asia/Kolkata")
    assert r.instant_utc == _utc(2026, 10, 5, 9, 0) and r.utc_offset == "+05:30"


def test_negative_offset_zone_with_dst_in_effect():
    r = resolve_local_time("2026-07-01T09:00", "America/Los_Angeles")
    assert r.instant_utc == _utc(2026, 7, 1, 16, 0) and r.utc_offset == "-07:00"
    w = resolve_local_time("2026-01-15T09:00", "America/Los_Angeles")
    assert w.instant_utc == _utc(2026, 1, 15, 17, 0) and w.utc_offset == "-08:00"


@pytest.mark.parametrize(
    "local,zone",
    [
        ("2026-03-08T02:30", "America/New_York"),        # US spring forward 02:00 -> 03:00
        ("2026-10-04T02:30", "Australia/Sydney"),        # southern-hemisphere spring forward
        ("2026-03-29T02:30", "Europe/Berlin"),           # EU spring forward 02:00 -> 03:00
        ("2018-11-04T00:30", "America/Sao_Paulo"),       # midnight gap
    ],
)
def test_nonexistent_dst_gap_time_is_rejected_never_shifted(local, zone):
    with pytest.raises(ValidationException) as exc:
        resolve_local_time(local, zone)
    assert "does not exist" in str(exc.value.message)


def test_gap_boundaries_are_valid():
    assert resolve_local_time("2026-03-08T01:59", "America/New_York").utc_offset == "-05:00"
    assert resolve_local_time("2026-03-08T03:00", "America/New_York").utc_offset == "-04:00"


def test_fall_back_overlap_resolves_to_the_first_occurrence():
    r = resolve_local_time("2026-11-01T01:30", "America/New_York")
    assert r.ambiguous is True
    assert r.instant_utc == _utc(2026, 11, 1, 5, 30)  # 01:30 EDT (-04:00), the EARLIER instant
    assert r.utc_offset == "-04:00"
    second_occurrence = _utc(2026, 11, 1, 6, 30)  # 01:30 EST — never chosen
    assert r.instant_utc < second_occurrence


def test_times_around_the_overlap_are_not_ambiguous():
    assert resolve_local_time("2026-11-01T00:30", "America/New_York").ambiguous is False
    assert resolve_local_time("2026-11-01T02:30", "America/New_York").ambiguous is False


def test_resolution_is_deterministic():
    a = resolve_local_time("2026-10-25T02:30", "Europe/Berlin")
    b = resolve_local_time("2026-10-25T02:30", "Europe/Berlin")
    assert a == b and a.ambiguous and a.utc_offset == "+02:00"


@pytest.mark.parametrize("zone", ["Asia/Kolkata", "America/New_York", "UTC", "Europe/London", "Australia/Sydney"])
def test_local_display_round_trip(zone):
    r = resolve_local_time("2026-09-30T10:15", zone)
    assert local_string(r.instant_utc, zone) == "2026-09-30T10:15"
    assert utc_offset_at(r.instant_utc, zone) == r.utc_offset


@pytest.mark.parametrize("bad", ["+05:30", "IST", "EST5EDT/../x", "Mars/Olympus", "../etc/passwd", "", "Asia/Kolkata/Extra/More/Deep", None, 5])
def test_only_real_iana_names_are_accepted(bad):
    with pytest.raises(ValidationException):
        validate_time_zone(bad)


@pytest.mark.parametrize(
    "bad",
    ["2026-10-05 14:30", "2026-10-05T14:30:00", "2026-10-05T14:30Z", "2026-10-05T14:30+05:30", "2026-13-05T14:30", "2026-02-30T10:00", "2026-10-05T25:00", "", "tomorrow"],
)
def test_local_time_format_is_strict(bad):
    with pytest.raises(ValidationException):
        resolve_local_time(bad, "UTC")


def test_business_context_time_zone_accepts_only_iana_names_or_null():
    assert BusinessContextUpsertRequest(time_zone="Asia/Kolkata").time_zone == "Asia/Kolkata"
    assert BusinessContextUpsertRequest(time_zone=None).time_zone is None
    for bad in ("+05:30", "IST", "not/azone"):
        with pytest.raises(ValueError):
            BusinessContextUpsertRequest(time_zone=bad)
