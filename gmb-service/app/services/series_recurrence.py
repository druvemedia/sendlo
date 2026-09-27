"""GMB-10G: the deterministic, timezone-aware recurrence engine (pure functions).

Supported patterns — structured, never cron, stdlib only (`datetime.date` +
`zoneinfo`, no `dateutil`):

  DAY   interval 1..30     every N local calendar days from `start_date`
                           (1 = daily, 2 = alternate days)
  WEEK  interval 1..4      the selected weekdays (0=Mon..6=Sun), in every Nth
                           Monday-based week counted from the week of `start_date`

One `local_time` ("HH:MM") per series; at most ONE occurrence per local date, so
an occurrence's identity is simply its local `date`. Recurrence is computed with
LOCAL-CALENDAR DATE arithmetic — never `scheduled_for + N hours/days` — so the
local clock time stays stable across DST. Only after the local date is chosen is
it resolved to a UTC instant (`resolve_occurrence`).

End conditions (mutually exclusive): none, `end_date` (inclusive, local), or
`max_occurrences` (<= 366) counting SLOTS of the pattern from `start_date`
(skipped / failed / expired slots still count).

DST at resolution time (a future occurrence has no human present to choose, so
this differs deliberately from the one-time 10F rule, which rejects a gap time):
  * spring-forward GAP (the local time does not exist): shifted FORWARD by the
    gap (02:30 -> 03:30) — the real resulting local time is returned and
    `dst_adjusted` is True;
  * fall-back OVERLAP (the local time occurs twice): the FIRST occurrence (the
    earlier instant), the same rule as 10F.

Nothing here reads the host clock; every function takes its inputs explicitly.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from app.services.schedule_time import LOCAL_TIME_FORMAT, format_utc_offset, validate_time_zone
from sendlo_shared.exceptions import ValidationException

FREQ_DAY = "DAY"
FREQ_WEEK = "WEEK"
WEEKDAY_NAMES = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
MAX_OCCURRENCES = 366
DAY_INTERVAL_MAX = 30
WEEK_INTERVAL_MAX = 4
_LOCAL_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


@dataclass(frozen=True)
class RecurrencePattern:
    frequency_unit: str
    interval: int
    weekdays: tuple[int, ...]  # sorted, unique, 0=Mon..6=Sun (empty for DAY)
    local_time: str  # "HH:MM"
    time_zone: str
    start_date: date
    end_date: date | None = None
    max_occurrences: int | None = None


@dataclass(frozen=True)
class ResolvedOccurrence:
    instant_utc: datetime  # timezone-aware UTC
    local: str  # the REAL local wall time "YYYY-MM-DDTHH:MM" (03:30 if 02:30 was in a gap)
    utc_offset: str
    dst_adjusted: bool
    ambiguous: bool


def weekday_numbers(names: list[str] | tuple[str, ...]) -> tuple[int, ...]:
    try:
        return tuple(sorted({WEEKDAY_NAMES.index(n) for n in names}))
    except ValueError:
        raise ValidationException("weekdays must be drawn from MON, TUE, WED, THU, FRI, SAT, SUN") from None


def weekday_labels(numbers: list[int] | tuple[int, ...] | None) -> list[str]:
    return [WEEKDAY_NAMES[n] for n in sorted(numbers or ())]


def validate_local_time(value: object) -> str:
    if not isinstance(value, str) or not _LOCAL_TIME_RE.fullmatch(value):
        raise ValidationException("local_time must be formatted HH:MM (24-hour)")
    return value


def validate_pattern(p: RecurrencePattern, *, today: date | None = None) -> None:
    """Strict structural validation. `today` (the LOCAL date in the series zone)
    is supplied only at creation, to enforce `start_date >= today`."""
    validate_local_time(p.local_time)
    validate_time_zone(p.time_zone)
    if p.frequency_unit == FREQ_DAY:
        if not 1 <= p.interval <= DAY_INTERVAL_MAX:
            raise ValidationException(f"interval must be between 1 and {DAY_INTERVAL_MAX} days")
        if p.weekdays:
            raise ValidationException("weekdays are only allowed for WEEK recurrence")
    elif p.frequency_unit == FREQ_WEEK:
        if not 1 <= p.interval <= WEEK_INTERVAL_MAX:
            raise ValidationException(f"interval must be between 1 and {WEEK_INTERVAL_MAX} weeks")
        if not p.weekdays:
            raise ValidationException("at least one weekday is required for WEEK recurrence")
        if any(not 0 <= n <= 6 for n in p.weekdays):
            raise ValidationException("weekdays must be drawn from MON..SUN")
    else:
        raise ValidationException("frequency_unit must be DAY or WEEK")
    if p.end_date is not None and p.max_occurrences is not None:
        raise ValidationException("end_date and max_occurrences are mutually exclusive")
    if p.max_occurrences is not None and not 1 <= p.max_occurrences <= MAX_OCCURRENCES:
        raise ValidationException(f"max_occurrences must be between 1 and {MAX_OCCURRENCES}")
    if p.end_date is not None and p.end_date < p.start_date:
        raise ValidationException("end_date must not be before start_date")
    if today is not None and p.start_date < today:
        raise ValidationException("start_date must be today or a future date in the series timezone")


# ------------------------------------------------------------------ date math
def _monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def matches(p: RecurrencePattern, d: date) -> bool:
    """Is local date `d` a slot of the pattern (ignoring end conditions)?"""
    if d < p.start_date:
        return False
    if p.frequency_unit == FREQ_DAY:
        return (d - p.start_date).days % p.interval == 0
    if d.weekday() not in p.weekdays:
        return False
    return ((_monday(d) - _monday(p.start_date)).days // 7) % p.interval == 0


def slots_before(p: RecurrencePattern, d: date) -> int:
    """How many pattern slots lie strictly before local date `d` (closed form)."""
    if d <= p.start_date:
        return 0
    if p.frequency_unit == FREQ_DAY:
        return ((d - p.start_date).days + p.interval - 1) // p.interval
    per_week = len(p.weekdays)
    week0 = _monday(p.start_date)
    weeks_since = (_monday(d) - week0).days // 7
    active_before = (weeks_since + p.interval - 1) // p.interval  # active weeks k in [0, weeks_since)
    count = 0
    if active_before > 0:
        first_week = sum(1 for wd in p.weekdays if week0 + timedelta(days=wd) >= p.start_date)
        count += first_week + (active_before - 1) * per_week
    if weeks_since % p.interval == 0:  # d's own week is active: its slots before d
        monday = _monday(d)
        count += sum(1 for wd in p.weekdays if p.start_date <= monday + timedelta(days=wd) < d)
    return count


def final_date(p: RecurrencePattern) -> date | None:
    """The last slot date implied by the end condition (None = unbounded)."""
    if p.end_date is not None:
        return p.end_date
    if p.max_occurrences is None:
        return None
    if p.frequency_unit == FREQ_DAY:
        return p.start_date + timedelta(days=(p.max_occurrences - 1) * p.interval)
    d = p.start_date
    while True:  # bounded: max 366 slots, at most 4 weeks apart
        if matches(p, d) and slots_before(p, d) == p.max_occurrences - 1:
            return d
        d += timedelta(days=1)


def dates_between(p: RecurrencePattern, from_date: date, until_date: date, *, limit: int | None = None) -> list[date]:
    """Slot dates in `[from_date, until_date]` (inclusive), ascending, honouring
    `start_date`, `end_date` and `max_occurrences`. Bounded by the caller's range
    (a materialization horizon is ~a week), never by the series' age."""
    d = max(from_date, p.start_date)
    stop = until_date if p.end_date is None else min(until_date, p.end_date)
    out: list[date] = []
    while d <= stop:
        if matches(p, d):
            if p.max_occurrences is not None and slots_before(p, d) >= p.max_occurrences:
                break
            out.append(d)
            if limit is not None and len(out) >= limit:
                break
        d += timedelta(days=1)
    return out


# ----------------------------------------------------------------- resolution
def resolve_occurrence(local_time: str, time_zone: str, d: date) -> ResolvedOccurrence:
    """Local date + local time + IANA zone -> UTC instant, with the DST rules in
    the module docstring."""
    zone = validate_time_zone(time_zone)
    hh, mm = (int(x) for x in validate_local_time(local_time).split(":"))
    naive = datetime.combine(d, time(hh, mm))
    first = naive.replace(tzinfo=zone, fold=0)
    instant = first.astimezone(timezone.utc)
    real_local = instant.astimezone(zone).replace(tzinfo=None)
    adjusted = real_local != naive  # a gap: the pre-transition offset lands after the gap
    ambiguous = (not adjusted) and first.utcoffset() != naive.replace(tzinfo=zone, fold=1).utcoffset()
    offset = instant.astimezone(zone).utcoffset()
    return ResolvedOccurrence(
        instant_utc=instant,
        local=real_local.strftime(LOCAL_TIME_FORMAT),
        utc_offset=format_utc_offset(offset),
        dst_adjusted=adjusted,
        ambiguous=ambiguous,
    )


def local_today(now_utc: datetime, time_zone: str) -> date:
    return now_utc.astimezone(validate_time_zone(time_zone)).date()
