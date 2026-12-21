"""`GET /api/v1/internal/gmb/users/{user_id}/locations/{location_id}` (Task 16): does this Google location belong to
this user, and is it turned on in Sendlo? review-service asks before it saves a link to it.

Internal service credential only; nginx has no route for `/api/v1/internal/*`. Answers yes or no, nothing about the
location itself. A location of someone else and one that doesn't exist give the same answer.
"""

import uuid

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.session import get_db
from app.repositories.gmb_location_repository import GmbLocationRepository
from sendlo_shared.responses import success_response
from sendlo_shared.security import build_service_auth_dependency

router = APIRouter()
_service_caller = build_service_auth_dependency(expected_credential=get_settings().admin_service_credential)


@router.get("/internal/gmb/users/{user_id}/locations/{location_id}", dependencies=[Depends(_service_caller)])
async def location_ownership(user_id: uuid.UUID, location_id: uuid.UUID, db: AsyncSession = Depends(get_db)) -> dict:
    location = await GmbLocationRepository(db).get_owned_by_user(location_id=location_id, user_id=user_id)
    return success_response(data={"owned": location is not None and location.enabled})
