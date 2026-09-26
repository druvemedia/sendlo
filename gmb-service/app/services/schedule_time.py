"""GMB-10F: owner-local wall time + IANA zone  ->  one unambiguous UTC instant.

The owner picks a LOCAL business time and an IANA timezone name; the server
persists the resolved UTC instant (`scheduled_for`, the only value ever used
for execution) plus the zone and the local string as an intent/display
snapshot. Only Python's `zoneinfo` is used — never a UTC offset supplied by a
client, the host's local zone, the browser, or the location's address.

DST rules (explicit, tested):
  * NONEXISTENT local time (the spring-forward gap, e.g. 02:30 on the night
    clocks jump 02:00 -> 03:00): rejected with `ValidationException` (HTTP
    422). It is never silently shifted.
  * AMBIGUOUS local time (the fall-back overlap, e.g. 01:30 occurring twice):
    resolved DETERMINISTICALLY to the FIRST occurrence (`fold=0`, the earlier
    instant / DST offset). The caller is told the resolved offset
    (`ResolvedLocalTime.utc_offset`) so the UI can show it.

`tzdata` is an explicit dependency (requirements.txt): the slim runtime image
ships no system zoneinfo, so `zoneinfo` falls back to that package.
"""

from __future__ import annotations

import re
import zoneinfo
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache

from sendlo_shared.exceptions import ValidationException

LOCAL_TIME_FORMAT = "%Y-%m-%dT%H:%M"
LOCAL_TIME_PATTERN = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$"
_LOCAL_RE = re.compile(LOCAL_TIME_PATTERN)
# IANA names only: `Area/Location[/Sub]` or a bare legacy name like `UTC`.
_TZ_NAME_RE = re.compile(r"^[A-Za-z0-9_+\-]+(/[A-Za-z0-9_+\-]+){0,2}$")


@lru_cache(maxsize=1)
def _available_zones() -> frozenset[str]:
    return frozenset(zoneinfo.available_timezones())


def validate_time_zone(name: str | None) -> zoneinfo.ZoneInfo:
    """A real IANA zone or `ValidationException`. Rejects offsets ("+05:30"),
    abbreviations ("IST"), paths, and anything not in the tz database."""
    if not isinstance(name, str) or not _TZ_NAME_RE.fullmatch(name) or name not in _available_zones():
        raise ValidationException("time_zone must be a valid IANA timezone name such as 'Asia/Kolkata'")
    return zoneinfo.ZoneInfo(name)


def format_utc_offset(offset) -> str:
    total_minutes = int(offset.total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    hours, minutes = divmod(abs(total_minutes), 60)
    return f"{sign}{hours:02d}:{minutes:02d}"


@dataclass(frozen=True)
class ResolvedLocalTime:
    instant_utc: datetime  # timezone-aware, tz == UTC
    local: str  # canonical "YYYY-MM-DDTHH:MM"
    time_zone: str
    utc_offset: str  # the offset that applies AT that instant, e.g. "-04:00"
    ambiguous: bool  # True when the local time occurred twice (first occurrence chosen)


def resolve_local_time(local: str, time_zone: str) -> ResolvedLocalTime:
    zone = validate_time_zone(time_zone)
    if not isinstance(local, str) or not _LOCAL_RE.fullmatch(local):
        raise ValidationException("scheduled_for_local must be formatted YYYY-MM-DDTHH:MM")
    try:
        naive = datetime.strptime(local, LOCAL_TIME_FORMAT)
    except ValueError:
        raise ValidationException("scheduled_for_local is not a valid calendar date/time") from None

    first = naive.replace(tzinfo=zone, fold=0)
    instant = first.astimezone(timezone.utc)
    # Round trip: a nonexistent (gap) wall time does not survive it.
    if instant.astimezone(zone).replace(tzinfo=None) != naive:
        raise ValidationException(
            f"{local} does not exist in {time_zone} (clocks skip forward over it); choose a different time"
        )
    second = naive.replace(tzinfo=zone, fold=1)
    ambiguous = first.utcoffset() != second.utcoffset()
    return ResolvedLocalTime(
        instant_utc=instant,
        local=naive.strftime(LOCAL_TIME_FORMAT),
        time_zone=time_zone,
        utc_offset=format_utc_offset(first.utcoffset()),
        ambiguous=ambiguous,
    )


def local_string(instant_utc: datetime, time_zone: str) -> str:
    """The local wall time for a stored instant (display reconstruction)."""
    return instant_utc.astimezone(validate_time_zone(time_zone)).strftime(LOCAL_TIME_FORMAT)


def utc_offset_at(instant_utc: datetime, time_zone: str) -> str:
    return format_utc_offset(instant_utc.astimezone(validate_time_zone(time_zone)).utcoffset())
