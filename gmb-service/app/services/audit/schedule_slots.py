"""GMB-AUDIT-5: recurring-audit slot arithmetic (pure functions — no I/O, never reads the host clock).

A schedule runs every `interval_weeks` (1, 2 or 4) on one `weekday` (0 = Monday .. 6 = Sunday) at `local_time`
in an IANA `time_zone`. Active weeks are counted from the Monday of `anchor_date`. Dates are chosen with
LOCAL-calendar arithmetic, and only then resolved to a UTC instant with the recurring-series DST rules
(`series_recurrence.resolve_occurrence`): a local time inside a spring-forward gap is shifted forward
(`dst_adjusted`), an ambiguous fall-back time takes the first instant.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.models.enums import AUDIT_SCHEDULE_INTERVAL_WEEKS
from app.services.schedule_time import validate_time_zone
from app.services.series_recurrence import WEEKDAY_NAMES, local_today, resolve_occurrence, validate_local_time
from sendlo_shared.exceptions import ValidationException

#: Average days per month used for the usage estimate shown before a schedule is enabled.
_DAYS_PER_MONTH = 30


@dataclass(frozen=True)
class Slot:
    instant_utc: datetime
    local: str  # real local wall time "YYYY-MM-DDTHH:MM"
    utc_offset: str
    dst_adjusted: bool


def validate_pattern(*, interval_weeks: object, weekday: object, local_time: object, time_zone: object) -> tuple[int, int, str, str]:
    """Strict validation; returns the normalised (interval_weeks, weekday 0..6, local_time, time_zone)."""
    if not isinstance(interval_weeks, int) or isinstance(interval_weeks, bool) or interval_weeks not in AUDIT_SCHEDULE_INTERVAL_WEEKS:
        raise ValidationException(
            "interval_weeks must be 1 (weekly), 2 (every 2 weeks) or 4 (every 4 weeks)",
            errors=[{"field": "interval_weeks", "code": "INVALID_INTERVAL"}],
        )
    if not isinstance(weekday, str) or weekday not in WEEKDAY_NAMES:
        raise ValidationException("weekday must be one of MON, TUE, WED, THU, FRI, SAT, SUN",
                                  errors=[{"field": "weekday", "code": "INVALID_WEEKDAY"}])
    validate_local_time(local_time)
    validate_time_zone(time_zone)  # type: ignore[arg-type]
    return interval_weeks, WEEKDAY_NAMES.index(weekday), local_time, time_zone  # type: ignore[return-value]


def _monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def is_slot_date(d: date, *, interval_weeks: int, weekday: int, anchor_date: date) -> bool:
    if d.weekday() != weekday or _monday(d) < _monday(anchor_date):
        return False
    return ((_monday(d) - _monday(anchor_date)).days // 7) % interval_weeks == 0


def next_slot(*, interval_weeks: int, weekday: int, local_time: str, time_zone: str, anchor_date: date,
              after_utc: datetime) -> Slot:
    """The first slot whose UTC instant is strictly after `after_utc`."""
    d = local_today(after_utc, time_zone) - timedelta(days=1)  # yesterday covers late-evening zone edges
    for _ in range(7 * max(AUDIT_SCHEDULE_INTERVAL_WEEKS) + 9):  # bounded: at most one full cycle + slack
        if is_slot_date(d, interval_weeks=interval_weeks, weekday=weekday, anchor_date=anchor_date):
            r = resolve_occurrence(local_time, time_zone, d)
            if r.instant_utc > after_utc:
                return Slot(instant_utc=r.instant_utc, local=r.local, utc_offset=r.utc_offset, dst_adjusted=r.dst_adjusted)
        d += timedelta(days=1)
    raise RuntimeError("no schedule slot found within one cycle")  # unreachable for a valid pattern


def runs_per_month(interval_weeks: int) -> float:
    """Expected scheduled audits per 30 days (shown to the owner before enabling)."""
    return round(_DAYS_PER_MONTH / (7 * interval_weeks), 1)
