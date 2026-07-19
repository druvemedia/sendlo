"""`GET /instagram/status` — what the frontend polls to know whether a user
still needs to connect Instagram, or reconnect an expired one. Authenticated
only, deliberately **not** gated behind Milestone 10's capability
dependency: a user must be able to check this regardless of where they are
in the flow (that's the whole point of the endpoint).
"""

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user_id
from app.db.session import get_db
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.schemas.oauth import InstagramStatusResponse
from sendlo_shared.responses import success_response

router = APIRouter()


@router.get("/instagram/status")
async def instagram_status(
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> dict:
    account = await InstagramAccountRepository(db).get_connected_for_user(user_id)

    if account is None:
        return success_response(data=InstagramStatusResponse(connected=False).model_dump())

    token_valid = account.token_expires_at is None or account.token_expires_at > datetime.now(timezone.utc)
    return success_response(
        data=InstagramStatusResponse(
            connected=True,
            username=account.username,
            account_type=account.account_type,
            token_valid=token_valid,
            webhook_subscribed=account.connected,
        ).model_dump()
    )
