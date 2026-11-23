"""GMB-AUDIT-5 API shapes: Action Center items and recurring audit schedules.

Responses contain no Google Content and no internal Google identifiers: actions carry Sendlo's fixed catalogue
text plus Sendlo ids; schedules carry the owner's own settings.

GMB-AUTOFIX-P1 (additive): every action carries `fix` — how it can be resolved today (`fix_modes.py`) — and its
`sendlo_action` is the catalogue's CURRENT mapping for the check, so a corrected or suspended mapping (photo upload,
Review Collector) shows immediately rather than when the next audit refreshes the row.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict

from app.models.gmb_audit_action import GmbAuditAction
from app.models.gmb_audit_schedule import GmbAuditSchedule
from app.services.audit.fix_modes import current_sendlo_action, fix_metadata
from app.services.audit.schedule_slots import runs_per_month
from app.services.gmb_audit_schedule_service import uses_ai
from app.services.schedule_time import local_string, utc_offset_at
from app.services.series_recurrence import WEEKDAY_NAMES


class ActionStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str
    dismiss_reason: str | None = None
    expected_version: int | None = None


class ScheduleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    interval_weeks: int
    weekday: str
    local_time: str
    time_zone: str
    expected_version: int | None = None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def action_dict(a: GmbAuditAction, settings) -> dict:
    return {
        "id": str(a.id),
        "location_id": str(a.gmb_location_id),
        "check_id": a.check_id,
        "severity": a.severity,
        "impact_area": a.impact_area,
        "area": a.area,
        "title": a.title,
        "recommendation": a.recommendation,
        "sendlo_action": current_sendlo_action(a.check_id),
        "last_outcome": a.last_outcome,
        "status": a.status,
        "status_changed_at": _iso(a.status_changed_at),
        "completed_at": _iso(a.completed_at),
        "dismissed_at": _iso(a.dismissed_at),
        "dismiss_reason": a.dismiss_reason,
        "verification": a.verification,
        "verified_at": _iso(a.verified_at),
        "verified_by_audit_id": str(a.verified_by_audit_id) if a.verified_by_audit_id else None,
        "first_detected_at": _iso(a.first_detected_at),
        "last_detected_at": _iso(a.last_detected_at),
        "times_detected": a.times_detected,
        # Traceability: the latest audit that detected it (null once that audit has expired) + its finding.
        "source": {
            "audit_id": str(a.last_audit_id) if a.last_audit_id else None,
            "finding_id": a.last_finding_id,
            "audit_available": a.last_audit_id is not None,
            "first_audit_id": str(a.first_audit_id) if a.first_audit_id else None,
            "first_finding_id": a.first_finding_id,
        },
        "expires_at": _iso(a.expires_at),
        "version": a.version,
        "fix": fix_metadata(a.check_id, settings),
    }


def schedule_dict(s: GmbAuditSchedule, settings) -> dict:
    next_local = local_string(s.next_run_at, s.time_zone) if s.next_run_at else None
    return {
        "id": str(s.id),
        "location_id": str(s.gmb_location_id),
        "status": s.status,
        "paused_reason": s.paused_reason,
        "interval_weeks": s.interval_weeks,
        "weekday": WEEKDAY_NAMES[s.weekday],
        "local_time": s.local_time,
        "time_zone": s.time_zone,
        "next_run_at": _iso(s.next_run_at),
        "next_run_local": next_local,
        "next_run_utc_offset": utc_offset_at(s.next_run_at, s.time_zone) if s.next_run_at else None,
        "last_run_at": _iso(s.last_run_at),
        "last_run_status": s.last_run_status,
        "last_run_reason": s.last_run_reason,
        "last_audit_id": str(s.last_audit_id) if s.last_audit_id else None,
        "consecutive_failures": s.consecutive_failures,
        "runs_queued": s.runs_queued,
        # Usage shown before/while enabling: each run is a full audit (Google reads; AI when enabled).
        "usage": {
            "estimated_runs_per_month": runs_per_month(s.interval_weeks),
            "uses_ai": uses_ai(settings),
        },
        "schedules_enabled": bool(settings.gmb_audit_schedules_enabled),
        "paused_at": _iso(s.paused_at),
        "cancelled_at": _iso(s.cancelled_at),
        "created_at": _iso(s.created_at),
        "updated_at": _iso(s.updated_at),
        "version": s.version,
    }


def schedule_options(settings) -> dict:
    """What the owner can choose, and what it costs, before any schedule exists."""
    return {
        "schedules_enabled": bool(settings.gmb_audit_schedules_enabled),
        "intervals": [{"interval_weeks": w, "estimated_runs_per_month": runs_per_month(w)} for w in (1, 2, 4)],
        "weekdays": list(WEEKDAY_NAMES),
        "uses_ai": uses_ai(settings),
        "max_schedules": settings.gmb_audit_schedule_max_per_user,
    }

