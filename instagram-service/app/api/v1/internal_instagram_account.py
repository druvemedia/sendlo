"""`/api/v1/internal/instagram-accounts` — admin-scoped, read-only, all-users
Instagram-connection listing/detail (Super Admin Control Plane project).
Consumed exclusively by admin-service, gated by the shared
`ADMIN_SERVICE_CREDENTIAL` (`get_admin_service_caller`), not a creator JWT —
instagram-service had zero admin-service integration before this project
(confirmed by the project's own audit). Mirrors `usage-service`'s
`/internal/usage/*` and payment-service's `/internal/subscriptions` shape.

Deliberately read-only, and deliberately never returns `access_token` — see
`app/schemas/internal_admin.py`'s docstring.
"""

import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_admin_purge_service, get_admin_service_caller, get_db, get_service_caller
from app.models.instagram_account import InstagramAccount
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.schemas.internal_admin import InternalInstagramAccountResponse, InternalInstagramSummaryResponse
from app.services.admin_purge_service import AdminPurgeService
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.responses import ResponseMetadata, success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()


def _to_response(account: InstagramAccount) -> InternalInstagramAccountResponse:
    token_valid = account.token_expires_at is not None and account.token_expires_at > datetime.now(timezone.utc)
    return InternalInstagramAccountResponse(
        id=account.id,
        user_id=account.user_id,
        instagram_user_id=account.instagram_user_id,
        username=account.username,
        name=account.name,
        account_type=account.account_type.value if account.account_type else None,
        connected=account.connected,
        token_valid=token_valid,
        token_expires_at=account.token_expires_at,
        last_refreshed_at=account.last_refreshed_at,
        followers_count=account.followers_count,
        media_count=account.media_count,
        profile_refreshed_at=account.profile_refreshed_at,
        created_at=account.created_at,
        updated_at=account.updated_at,
    )


@router.get("/instagram-accounts/summary")
async def get_instagram_accounts_summary(
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    db: AsyncSession = Depends(get_db),
) -> dict:
    summary = await InstagramAccountRepository(db).count_summary()
    return success_response(data=InternalInstagramSummaryResponse(**summary).model_dump(mode="json"))


@router.get("/instagram-accounts/token-expiring-soon")
async def list_instagram_accounts_token_expiring_soon(
    within_days: int = Query(default=3, ge=1, le=90),
    caller=Depends(get_service_caller),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Notification Platform project, Gate 6 — called directly by
    notification-service's scheduled poller (`get_service_caller`, NOT
    `get_admin_service_caller`: an unattended peer-service read, not an
    admin action). Reuses `get_by_token_expiring_before` EXACTLY as
    `token_refresh_worker.py` already does (same query, same semantics) —
    just with notification-service's OWN, smaller `within_days` window
    rather than that worker's `TOKEN_REFRESH_BEFORE_EXPIRY_DAYS` (that
    worker already tries to silently refresh well before this notification
    would ever fire; this check is a heads-up for the smaller set of
    accounts still connected but genuinely close to expiry despite that).
    Registered before `/instagram-accounts/{account_id}` so it is never
    shadowed by that path-parameter route."""
    cutoff = datetime.now(timezone.utc) + timedelta(days=within_days)
    accounts = await InstagramAccountRepository(db).get_by_token_expiring_before(cutoff)
    data = [_to_response(account).model_dump(mode="json") for account in accounts]
    return success_response(data=data)


@router.get("/instagram-accounts")
async def list_instagram_accounts(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    connected: bool | None = Query(default=None),
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    db: AsyncSession = Depends(get_db),
) -> dict:
    items, total = await InstagramAccountRepository(db).list_page(
        offset=(page - 1) * page_size, limit=page_size, connected=connected
    )
    data = [_to_response(item).model_dump(mode="json") for item in items]
    return success_response(data=data, metadata=ResponseMetadata(page=page, page_size=page_size, total=total))


@router.get("/instagram-accounts/{account_id}")
async def get_instagram_account(
    account_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    db: AsyncSession = Depends(get_db),
) -> dict:
    account = await InstagramAccountRepository(db).get_by_id(account_id)
    if account is None:
        raise NotFoundException("Instagram account not found")
    return success_response(data=_to_response(account).model_dump(mode="json"))


@router.get("/users/{user_id}/instagram-user-ids")
async def list_user_instagram_user_ids(
    user_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPurgeService = Depends(get_admin_purge_service),
) -> dict:
    """Sendlo V1.1.3: the Instagram account ids (connected or not) owned by
    `user_id` — read by admin-service's account-deletion worker before this
    service's purge so webhook-service can delete those accounts' raw events.
    Admin-service credential only."""
    return success_response(data={"instagram_user_ids": await service.list_instagram_user_ids(user_id)})


@router.delete("/users/{user_id}/purge")
async def purge_user_instagram_accounts(
    user_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPurgeService = Depends(get_admin_purge_service),
) -> dict:
    """One step of admin-service's cross-service user hard-delete saga —
    see `app/services/admin_purge_service.py`. Never called directly by a
    human; no reason/confirmation parameter of its own, since that
    confirmation already happened once at the saga's entry point in
    admin-service."""
    result = await service.purge_user(user_id)
    return success_response(data=result, message="Instagram data purged")
