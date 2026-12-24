"""`POST /api/v1/internal/sessions/status` — is one sign-in session still
live?

Access tokens are stateless and last up to 15 minutes, so a token keeps
verifying after its session was ended (logout, "sign out everywhere", phone
change, phone recovery, refresh-token reuse). A peer service that must not
act for an ended session asks here with the token's `sid` and `sub`.
notification-service does this before and again just before committing a
device push-token registration, so a revoked session cannot re-register a
push token (docs/notifications/PUSH_SESSION_VALIDATION.md).

Peer-service credential (`get_service_caller`): no human admin is involved.
The answer is a single boolean: no session details, no reason, no user
data. An unknown session, another user's session, an expired or revoked
session, and an account that may no longer sign in all answer `false`
alike. nginx has no location for `/api/v1/internal/*`.
"""

import uuid

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_service_caller
from app.db.session import get_db
from app.repositories.session_repository import SessionRepository
from sendlo_shared.responses import success_response

router = APIRouter()


class SessionStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: uuid.UUID
    user_id: uuid.UUID


@router.post("/sessions/status")
async def get_session_status(
    payload: SessionStatusRequest,
    _caller: None = Depends(get_service_caller),
    db: AsyncSession = Depends(get_db),
) -> dict:
    active = await SessionRepository(db).is_active_for_user(payload.session_id, payload.user_id)
    return success_response(data={"active": active})
