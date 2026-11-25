"""`GET /api/v1/internal/account-restrictions` — the authoritative snapshot
of restricted user ids that the six outbound-action services mirror into
their own `account_restriction_snapshot` table (Sendlo V1.1,
docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md §5.7 / §5.7.8;
`sendlo_shared.account_restrictions`).

Peer-service credential (`get_service_caller`): no human admin is involved.
Not gated by `ACCOUNT_DELETION_ENABLED`: enforcement must keep working for
requests created before the flag is turned off. Returns ids only (UUIDs),
never names, emails or phones; nginx has no location for `/api/v1/internal/*`.
"""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_service_caller
from app.core.config import get_settings
from app.db.session import get_db
from app.repositories.account_deletion_request_repository import AccountDeletionRequestRepository
from sendlo_shared.responses import success_response

router = APIRouter()


@router.get("/account-restrictions")
async def get_account_restrictions(
    _caller: None = Depends(get_service_caller),
    db: AsyncSession = Depends(get_db),
) -> dict:
    snapshot = await AccountDeletionRequestRepository(db).restriction_snapshot(
        tombstone_minutes=get_settings().effective_tombstone_minutes
    )
    return success_response(
        data={
            "user_ids": snapshot["user_ids"],
            "count": len(snapshot["user_ids"]),
            "server_time": snapshot["server_time"].isoformat(),
        }
    )
