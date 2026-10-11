"""GMB-AUDIT-5 recurring audits: owner-facing service (`GmbAuditScheduleService`), the worker's trigger step
(`trigger_due_schedule`) and run-outcome bookkeeping (`record_scheduled_outcome`).

A scheduled run is an ORDINARY audit (same eligibility, same worker, same retries, same retention) tagged with
its slot (`schedule_id`, `scheduled_for`). See `GmbAuditSchedule` for the concurrency design. Summary:

  * trigger: lock the due row (`FOR UPDATE SKIP LOCKED`, re-checking ACTIVE + due), check eligibility, insert the
    audit (slot unique), advance `next_run_at` past now — one transaction. Missed slots (worker down) are not
    replayed: one run for the overdue slot, then the next future slot.
  * ineligible at run time -> no audit; the schedule pauses with a reason (ACCOUNT_DISCONNECTED,
    LOCATION_CONTENT_EXPIRED, LOCATION_UNAVAILABLE) — never a retry loop.
  * a manual audit already running for the location -> the slot is SKIPPED (no second run).
  * outcome (post-completion follow-up): success resets `consecutive_failures`; a FAILED run increments it; an
    auth/location failure pauses at once; `breaker_threshold` failures in a row pause (CONSECUTIVE_FAILURES).
    Retries inside one run are the audit worker's own bounded retries (`GMB_AUDIT_MAX_ATTEMPTS`).
  * pause / cancel withdraw a scheduled run that has not started yet; a run already collecting finishes.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from app.models.enums import GmbAuditScheduleStatus as SS
from app.models.gmb_audit import GmbAudit
from app.models.gmb_audit_schedule import GmbAuditSchedule
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_audit_repository import ActiveAuditExists, GmbAuditRepository, ScheduleSlotTaken
from app.repositories.gmb_audit_schedule_repository import GmbAuditScheduleRepository, ScheduleExists
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.services.audit.catalog import CATALOG_VERSION, ENGINE_VERSION
from app.services.audit.schedule_slots import next_slot, validate_pattern
from app.services.series_recurrence import local_today
from sendlo_shared.exceptions import ConflictException, NotFoundException
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.audit_schedule")

#: Audit failure reasons that mean "stop until the owner fixes the connection" -> immediate pause reason.
_PAUSE_ON_FAILURE = {
    "account_disconnected": "ACCOUNT_DISCONNECTED",
    "google_auth_failed": "ACCOUNT_DISCONNECTED",
    "location_unavailable": "LOCATION_CONTENT_EXPIRED",
}


def _conflict(message: str, code: str) -> ConflictException:
    return ConflictException(message, errors=[{"code": code}])


def uses_ai(settings) -> bool:
    return str(settings.gmb_audit_ai_provider).strip().lower() not in ("template", "none", "")


class GmbAuditScheduleService:
    def __init__(self, *, settings, schedule_repo: GmbAuditScheduleRepository, audit_repo: GmbAuditRepository,
                 location_repo: GmbLocationRepository, account_repo: GmbAccountRepository) -> None:
        self._settings = settings
        self._schedules = schedule_repo
        self._audits = audit_repo
        self._locations = location_repo
        self._accounts = account_repo

    def _require_enabled(self) -> None:
        if not self._settings.gmb_audit_schedules_enabled:
            raise _conflict("Recurring audits are not available yet", "SCHEDULES_DISABLED")

    async def _eligible_location(self, *, user_id: uuid.UUID, location_id: uuid.UUID):
        """Same eligibility as a manual audit (`GmbAuditService.create`)."""
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id,
                                                           now=datetime.now(timezone.utc))
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        account = await self._accounts.get_by_id(location.gmb_account_id)
        if account is None or not account.connected:
            raise _conflict("The Google account for this location is not connected; reconnect it first",
                            "ACCOUNT_DISCONNECTED")
        if location.google_location_resource is None:
            raise _conflict("Google Business Profile data for this location has expired; open your locations again "
                            "to refresh it", "LOCATION_CONTENT_EXPIRED")
        return location

    async def get_for_location(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> GmbAuditSchedule | None:
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id)
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        return await self._schedules.get_live_for_location(location_id=location_id, user_id=user_id)

    async def get(self, *, user_id: uuid.UUID, schedule_id: uuid.UUID) -> GmbAuditSchedule:
        schedule = await self._schedules.get_owned(schedule_id=schedule_id, user_id=user_id)
        if schedule is None:
            raise NotFoundException("Audit schedule not found")
        return schedule

    async def create(self, *, user_id: uuid.UUID, location_id: uuid.UUID, interval_weeks, weekday, local_time,
                     time_zone) -> GmbAuditSchedule:
        self._require_enabled()
        interval, wd, lt, tz = validate_pattern(interval_weeks=interval_weeks, weekday=weekday,
                                                local_time=local_time, time_zone=time_zone)
        location = await self._eligible_location(user_id=user_id, location_id=location_id)
        if await self._schedules.get_live_for_location(location_id=location.id, user_id=user_id) is not None:
            raise _conflict("This location already has a recurring audit schedule", "SCHEDULE_EXISTS")
        if await self._schedules.count_live_for_user(user_id) >= self._settings.gmb_audit_schedule_max_per_user:
            raise _conflict("You have reached the maximum number of recurring audit schedules",
                            "SCHEDULE_LIMIT_REACHED")
        now = datetime.now(timezone.utc)
        anchor = local_today(now, tz)
        slot = next_slot(interval_weeks=interval, weekday=wd, local_time=lt, time_zone=tz, anchor_date=anchor,
                         after_utc=now)
        try:
            schedule = await self._schedules.insert({
                "user_id": user_id, "gmb_location_id": location.id, "status": SS.ACTIVE.value,
                "interval_weeks": interval, "weekday": wd, "local_time": lt, "time_zone": tz, "anchor_date": anchor,
                "next_run_at": slot.instant_utc,
            })
        except ScheduleExists:
            raise _conflict("This location already has a recurring audit schedule", "SCHEDULE_EXISTS") from None
        logger.info("gmb_audit_schedule.created", extra={"schedule_id": str(schedule.id), "interval_weeks": interval})
        return schedule

    async def update(self, *, user_id: uuid.UUID, schedule_id: uuid.UUID, interval_weeks, weekday, local_time,
                     time_zone, expected_version: int | None) -> GmbAuditSchedule:
        schedule = await self.get(user_id=user_id, schedule_id=schedule_id)
        if schedule.status == SS.CANCELLED.value:
            raise _conflict("This schedule was cancelled; create a new one", "SCHEDULE_CANCELLED")
        interval, wd, lt, tz = validate_pattern(interval_weeks=interval_weeks, weekday=weekday,
                                                local_time=local_time, time_zone=time_zone)
        now = datetime.now(timezone.utc)
        anchor = local_today(now, tz)
        values = {"interval_weeks": interval, "weekday": wd, "local_time": lt, "time_zone": tz, "anchor_date": anchor}
        if schedule.status == SS.ACTIVE.value:
            values["next_run_at"] = next_slot(interval_weeks=interval, weekday=wd, local_time=lt, time_zone=tz,
                                              anchor_date=anchor, after_utc=now).instant_utc
        ok = await self._schedules.update_if(
            schedule_id=schedule.id, user_id=user_id, statuses=(schedule.status,),
            version=expected_version if expected_version is not None else schedule.version, values=values)
        if not ok:
            raise _conflict("This schedule was changed elsewhere; reload it and try again", "VERSION_CONFLICT")
        return await self.get(user_id=user_id, schedule_id=schedule_id)

    async def pause(self, *, user_id: uuid.UUID, schedule_id: uuid.UUID) -> GmbAuditSchedule:
        schedule = await self.get(user_id=user_id, schedule_id=schedule_id)
        if schedule.status == SS.PAUSED.value:
            return schedule
        if schedule.status != SS.ACTIVE.value:
            raise _conflict("Only an active schedule can be paused", "INVALID_SCHEDULE_STATE")
        ok = await self._schedules.update_if(
            schedule_id=schedule.id, user_id=user_id, statuses=(SS.ACTIVE.value,), version=None,
            values={"status": SS.PAUSED.value, "paused_reason": "OWNER", "paused_at": datetime.now(timezone.utc),
                    "next_run_at": None})
        if not ok:
            raise _conflict("This schedule was changed elsewhere; reload it and try again", "VERSION_CONFLICT")
        await self._withdraw(schedule.id, reason="schedule_paused")
        logger.info("gmb_audit_schedule.paused", extra={"schedule_id": str(schedule.id), "reason": "OWNER"})
        return await self.get(user_id=user_id, schedule_id=schedule_id)

    async def resume(self, *, user_id: uuid.UUID, schedule_id: uuid.UUID) -> GmbAuditSchedule:
        self._require_enabled()
        schedule = await self.get(user_id=user_id, schedule_id=schedule_id)
        if schedule.status == SS.ACTIVE.value:
            return schedule
        if schedule.status != SS.PAUSED.value:
            raise _conflict("Only a paused schedule can be resumed", "INVALID_SCHEDULE_STATE")
        await self._eligible_location(user_id=user_id, location_id=schedule.gmb_location_id)
        now = datetime.now(timezone.utc)
        slot = next_slot(interval_weeks=schedule.interval_weeks, weekday=schedule.weekday, local_time=schedule.local_time,
                         time_zone=schedule.time_zone, anchor_date=schedule.anchor_date, after_utc=now)
        ok = await self._schedules.update_if(
            schedule_id=schedule.id, user_id=user_id, statuses=(SS.PAUSED.value,), version=None,
            values={"status": SS.ACTIVE.value, "paused_reason": None, "paused_at": None,
                    "next_run_at": slot.instant_utc, "consecutive_failures": 0})
        if not ok:
            raise _conflict("This schedule was changed elsewhere; reload it and try again", "VERSION_CONFLICT")
        logger.info("gmb_audit_schedule.resumed", extra={"schedule_id": str(schedule.id)})
        return await self.get(user_id=user_id, schedule_id=schedule_id)

    async def cancel(self, *, user_id: uuid.UUID, schedule_id: uuid.UUID) -> GmbAuditSchedule:
        schedule = await self.get(user_id=user_id, schedule_id=schedule_id)
        if schedule.status == SS.CANCELLED.value:
            return schedule
        ok = await self._schedules.update_if(
            schedule_id=schedule.id, user_id=user_id, statuses=(SS.ACTIVE.value, SS.PAUSED.value), version=None,
            values={"status": SS.CANCELLED.value, "cancelled_at": datetime.now(timezone.utc), "next_run_at": None})
        if not ok:
            raise _conflict("This schedule was changed elsewhere; reload it and try again", "VERSION_CONFLICT")
        await self._withdraw(schedule.id, reason="schedule_cancelled")
        logger.info("gmb_audit_schedule.cancelled", extra={"schedule_id": str(schedule.id)})
        return await self.get(user_id=user_id, schedule_id=schedule_id)

    async def _withdraw(self, schedule_id: uuid.UUID, *, reason: str) -> None:
        withdrawn = await self._audits.withdraw_queued_for_schedule(schedule_id)
        if withdrawn:
            await self._schedules.update_if(schedule_id=schedule_id, user_id=None,
                                            statuses=tuple(s.value for s in SS), version=None,
                                            values={"last_run_status": "WITHDRAWN", "last_run_reason": reason})
            logger.info("gmb_audit_schedule.run_withdrawn", extra={"schedule_id": str(schedule_id), "reason": reason})


# ============================================================================ worker side
async def trigger_due_schedule(session, settings, schedule_id: uuid.UUID) -> str:
    """One due schedule, in the caller's transaction (the caller commits). Returns an outcome code."""
    schedules = GmbAuditScheduleRepository(session)
    audits = GmbAuditRepository(session)
    row = await schedules.lock_due(schedule_id)
    if row is None:
        return "not_due"  # paused/cancelled/advanced meanwhile, or another worker holds it
    now = datetime.now(timezone.utc)
    slot_at = row.next_run_at
    nxt = next_slot(interval_weeks=row.interval_weeks, weekday=row.weekday, local_time=row.local_time,
                    time_zone=row.time_zone, anchor_date=row.anchor_date, after_utc=max(now, slot_at)).instant_utc

    async def _pause(reason: str, run_reason: str) -> str:
        await schedules.update_if(schedule_id=row.id, user_id=None, statuses=(SS.ACTIVE.value,), version=None,
                                  values={"status": SS.PAUSED.value, "paused_reason": reason, "paused_at": now,
                                          "next_run_at": None, "last_run_at": now, "last_run_status": "SKIPPED",
                                          "last_run_reason": run_reason})
        logger.info("gmb_audit_schedule.auto_paused", extra={"schedule_id": str(row.id), "reason": reason})
        return f"paused_{reason.lower()}"

    location = await GmbLocationRepository(session).get_owned_by_user(location_id=row.gmb_location_id,
                                                                      user_id=row.user_id, now=now)
    if location is None:
        return await _pause("LOCATION_UNAVAILABLE", "location_unavailable")
    account = await GmbAccountRepository(session).get_by_id(location.gmb_account_id)
    if account is None or not account.connected:
        return await _pause("ACCOUNT_DISCONNECTED", "account_disconnected")
    if location.google_location_resource is None:
        return await _pause("LOCATION_CONTENT_EXPIRED", "location_content_expired")

    skip_reason = None
    audit = None
    if await audits.get_active_for_location(location.id) is not None:
        skip_reason = "audit_already_running"
    else:
        try:
            audit = await audits.insert(user_id=row.user_id, location_id=location.id, engine_version=ENGINE_VERSION,
                                        catalog_version=CATALOG_VERSION, schedule_id=row.id, scheduled_for=slot_at)
        except ActiveAuditExists:
            skip_reason = "audit_already_running"
        except ScheduleSlotTaken:
            skip_reason = "slot_already_queued"  # defence in depth: the row lock already prevents this
    values = {"next_run_at": nxt, "last_run_at": now}
    if audit is not None:
        values.update(last_audit_id=audit.id, last_run_status="QUEUED", last_run_reason=None,
                      runs_queued=row.runs_queued + 1)
    else:
        values.update(last_run_status="SKIPPED", last_run_reason=skip_reason)
    await schedules.update_if(schedule_id=row.id, user_id=None, statuses=(SS.ACTIVE.value,), version=None, values=values)
    logger.info("gmb_audit_schedule.triggered", extra={
        "schedule_id": str(row.id), "audit_id": str(audit.id) if audit else None,
        "outcome": "queued" if audit else skip_reason})
    return "queued" if audit is not None else f"skipped_{skip_reason}"


async def record_scheduled_outcome(session, settings, audit: GmbAudit) -> str | None:
    """Post-completion bookkeeping for a scheduled run (caller's transaction). Only the schedule's CURRENT run
    (`last_audit_id`) updates it — an older run finishing late never overwrites a newer one."""
    if audit.schedule_id is None:
        return None
    schedules = GmbAuditScheduleRepository(session)
    row = await schedules.lock(audit.schedule_id)
    if row is None or row.last_audit_id != audit.id:
        return None
    values: dict = {"last_run_status": audit.status, "last_run_reason": audit.failure_reason}
    outcome = "recorded"
    if audit.status == "FAILED":
        failures = row.consecutive_failures + 1
        values["consecutive_failures"] = failures
        pause_reason = _PAUSE_ON_FAILURE.get(audit.failure_reason or "")
        if pause_reason is None and failures >= settings.gmb_audit_schedule_breaker_threshold:
            pause_reason = "CONSECUTIVE_FAILURES"
        if pause_reason is not None and row.status == SS.ACTIVE.value:
            values.update(status=SS.PAUSED.value, paused_reason=pause_reason, paused_at=datetime.now(timezone.utc),
                          next_run_at=None)
            outcome = f"paused_{pause_reason.lower()}"
            logger.info("gmb_audit_schedule.auto_paused", extra={"schedule_id": str(row.id), "reason": pause_reason})
    else:
        values["consecutive_failures"] = 0
    await schedules.update_if(schedule_id=row.id, user_id=None, statuses=tuple(s.value for s in SS), version=None,
                              values=values)
    return outcome
