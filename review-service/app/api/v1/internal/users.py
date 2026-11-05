"""Sendlo V1.1 account-deletion saga steps for review-service (product
decision D6, 2026-11-06 — see `app/services/admin_purge_service.py`):

- `POST /api/v1/internal/users/{user_id}/review-collection/stop`
  (step `review-service`): deactivate collection; delete nothing.
- `POST /api/v1/internal/users/{user_id}/review-data/retention`
  (step `review-service:historical-retention`): verify collection is stopped
  and return the retention record (counts, decision, open D1 period).

Admin-service credential only (`get_admin_service_caller`); review-service's
`/api/v1/internal/*` has no nginx location.
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_admin_purge_service, get_admin_service_caller
from app.services.admin_purge_service import AdminPurgeService
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter(prefix="/internal")


@router.post("/users/{user_id}/review-collection/stop")
async def stop_user_review_collection(
    user_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPurgeService = Depends(get_admin_purge_service),
) -> dict:
    result = await service.stop_collection(user_id)
    return success_response(data=result, message="Review collection stopped; historical data retained (D6)")


@router.post("/users/{user_id}/review-data/retention")
async def record_user_review_data_retention(
    user_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPurgeService = Depends(get_admin_purge_service),
) -> dict:
    result = await service.record_retention(user_id)
    return success_response(data=result, message="Historical review data retained; access removed (D6)")
