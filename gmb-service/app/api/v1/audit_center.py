"""GMB-AUDIT-5 HTTP API: the Action Center and recurring audit schedules.

  GET    /gmb/actions                              owner's actions (?location_id= ?view= ?page= ?page_size=)
  GET    /gmb/actions/summary                      counts per view (?location_id=)
  GET    /gmb/actions/{action_id}                  one action
  PATCH  /gmb/actions/{action_id}                  owner status change {status, dismiss_reason?, expected_version?}

  GET    /gmb/audit-schedules/options              cadences, usage estimate, whether schedules are enabled
  GET    /gmb/locations/{location_id}/audit-schedule   the location's schedule (data: null when none)
  POST   /gmb/locations/{location_id}/audit-schedule   create (201)
  GET    /gmb/audit-schedules/{schedule_id}
  PUT    /gmb/audit-schedules/{schedule_id}        change cadence/time/zone {..., expected_version?}
  POST   /gmb/audit-schedules/{schedule_id}/pause | /resume
  DELETE /gmb/audit-schedules/{schedule_id}        cancel (terminal)

Ownership always comes from the token (user -> account -> location); a foreign id is a plain 404. Nothing here
calls Google or an AI provider; scheduled runs are queued by the audit worker.
"""

import uuid

from fastapi import APIRouter, Depends, Query

from app.api.deps import (
    get_audit_action_service,
    get_audit_schedule_service,
    get_current_user_id,
    get_unrestricted_user_id,
)
from app.core.redis import redis_client
from app.schemas.audit_center import ActionStatusRequest, ScheduleRequest, action_dict, schedule_dict, schedule_options
from app.services.gmb_audit_action_service import GmbAuditActionService
from app.services.gmb_audit_schedule_service import GmbAuditScheduleService
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter()

action_update_rate_limit = build_rate_limit_dependency(redis_client, limit=60, window_seconds=60, scope="gmb-action-update")
schedule_create_rate_limit = build_rate_limit_dependency(redis_client, limit=10, window_seconds=60, scope="gmb-audit-schedule-create")
schedule_update_rate_limit = build_rate_limit_dependency(redis_client, limit=20, window_seconds=60, scope="gmb-audit-schedule-update")
schedule_state_rate_limit = build_rate_limit_dependency(redis_client, limit=10, window_seconds=60, scope="gmb-audit-schedule-state")


def _cfg():
    import app.api.deps as deps  # read at call time (tests may swap settings)

    return deps.settings


# ================================================================== Action Center
@router.get("/gmb/actions")
async def list_actions(
    location_id: uuid.UUID | None = Query(default=None),
    view: str = Query(default="open", max_length=16),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=50),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbAuditActionService = Depends(get_audit_action_service),
) -> dict:
    rows, total = await service.list(user_id=user_id, location_id=location_id, view=view,
                                     offset=(page - 1) * page_size, limit=page_size)
    return success_response(data=[action_dict(a, _cfg()) for a in rows],
                            metadata=ResponseMetadata(page=page, page_size=page_size, total=total))


@router.get("/gmb/actions/summary")
async def action_summary(
    location_id: uuid.UUID | None = Query(default=None),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbAuditActionService = Depends(get_audit_action_service),
) -> dict:
    return success_response(data=await service.counts(user_id=user_id, location_id=location_id))


@router.get("/gmb/actions/{action_id}")
async def get_action(
    action_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbAuditActionService = Depends(get_audit_action_service),
) -> dict:
    return success_response(data=action_dict(await service.get(user_id=user_id, action_id=action_id), _cfg()))


@router.patch("/gmb/actions/{action_id}", dependencies=[Depends(action_update_rate_limit)])
async def update_action(
    action_id: uuid.UUID,
    body: ActionStatusRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbAuditActionService = Depends(get_audit_action_service),
) -> dict:
    action = await service.set_status(user_id=user_id, action_id=action_id, status=body.status,
                                      dismiss_reason=body.dismiss_reason, expected_version=body.expected_version)
    return success_response(data=action_dict(action, _cfg()))


# ============================================================== recurring audits
@router.get("/gmb/audit-schedules/options")
async def get_schedule_options(user_id: uuid.UUID = Depends(get_current_user_id)) -> dict:
    return success_response(data=schedule_options(_cfg()))


@router.get("/gmb/locations/{location_id}/audit-schedule")
async def get_location_schedule(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbAuditScheduleService = Depends(get_audit_schedule_service),
) -> dict:
    schedule = await service.get_for_location(user_id=user_id, location_id=location_id)
    return success_response(data=schedule_dict(schedule, _cfg()) if schedule else None)


@router.post("/gmb/locations/{location_id}/audit-schedule", status_code=201,
             dependencies=[Depends(schedule_create_rate_limit)])
async def create_schedule(
    location_id: uuid.UUID,
    body: ScheduleRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbAuditScheduleService = Depends(get_audit_schedule_service),
) -> dict:
    schedule = await service.create(user_id=user_id, location_id=location_id, interval_weeks=body.interval_weeks,
                                    weekday=body.weekday, local_time=body.local_time, time_zone=body.time_zone)
    return success_response(data=schedule_dict(schedule, _cfg()))


@router.get("/gmb/audit-schedules/{schedule_id}")
async def get_schedule(
    schedule_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbAuditScheduleService = Depends(get_audit_schedule_service),
) -> dict:
    return success_response(data=schedule_dict(await service.get(user_id=user_id, schedule_id=schedule_id), _cfg()))


@router.put("/gmb/audit-schedules/{schedule_id}", dependencies=[Depends(schedule_update_rate_limit)])
async def update_schedule(
    schedule_id: uuid.UUID,
    body: ScheduleRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbAuditScheduleService = Depends(get_audit_schedule_service),
) -> dict:
    schedule = await service.update(user_id=user_id, schedule_id=schedule_id, interval_weeks=body.interval_weeks,
                                    weekday=body.weekday, local_time=body.local_time, time_zone=body.time_zone,
                                    expected_version=body.expected_version)
    return success_response(data=schedule_dict(schedule, _cfg()))


@router.post("/gmb/audit-schedules/{schedule_id}/pause", dependencies=[Depends(schedule_state_rate_limit)])
async def pause_schedule(
    schedule_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbAuditScheduleService = Depends(get_audit_schedule_service),
) -> dict:
    return success_response(data=schedule_dict(await service.pause(user_id=user_id, schedule_id=schedule_id), _cfg()))


@router.post("/gmb/audit-schedules/{schedule_id}/resume", dependencies=[Depends(schedule_state_rate_limit)])
async def resume_schedule(
    schedule_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbAuditScheduleService = Depends(get_audit_schedule_service),
) -> dict:
    return success_response(data=schedule_dict(await service.resume(user_id=user_id, schedule_id=schedule_id), _cfg()))


@router.delete("/gmb/audit-schedules/{schedule_id}", dependencies=[Depends(schedule_state_rate_limit)])
async def cancel_schedule(
    schedule_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbAuditScheduleService = Depends(get_audit_schedule_service),
) -> dict:
    return success_response(data=schedule_dict(await service.cancel(user_id=user_id, schedule_id=schedule_id), _cfg()))
