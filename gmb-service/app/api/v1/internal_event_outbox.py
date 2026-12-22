"""Unified Notifications Phase 1.1: `GET /api/v1/internal/gmb/event-outbox/health`.

Read-only health of `gmb.gmb_event_outbox` and of `gmb-event-publisher`: counts, ages,
timestamps, exception class names and a list of named problems
(`app/services/gmb_event_outbox_monitor.py`). Never a payload, user id, event id, review or post
text, error message, token or database detail. Nothing here publishes, retries, replays, deletes or
edits a row.

Internal service credential only (the same one the account-restriction status probe takes), and no
nginx location serves `/api/v1/internal/*`. Always answers 200 with `status` healthy / degraded /
unknown: a monitoring failure is reported in the body, never raised.
"""

from fastapi import APIRouter, Depends

from app.api.deps import get_internal_service_caller, get_outbox_health_monitor
from sendlo_shared.responses import success_response

router = APIRouter()


@router.get("/internal/gmb/event-outbox/health")
async def event_outbox_health(
    _caller=Depends(get_internal_service_caller),
    monitor=Depends(get_outbox_health_monitor),
) -> dict:
    return success_response(data=await monitor.report())
