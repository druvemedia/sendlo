"""FastAPI dependency wiring for usage-service's routes."""

import uuid

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.redis import redis_client
from app.services.admin_purge_service import AdminPurgeService
from app.db.session import get_db
from app.repositories.usage_ledger_repository import UsageLedgerRepository
from app.repositories.usage_period_repository import UsagePeriodRepository
from app.services.usage_query_service import UsageQueryService
from sendlo_shared.security import (
    build_admin_service_auth_dependency,
    build_current_user_id_dependency,
    build_service_auth_dependency,
)

settings = get_settings()


def get_usage_query_service(db: AsyncSession = Depends(get_db)) -> UsageQueryService:
    return UsageQueryService(
        period_repo=UsagePeriodRepository(db), ledger_repo=UsageLedgerRepository(db), redis_client=redis_client
    )


_get_current_user_id_str = build_current_user_id_dependency(
    secret_key=settings.jwt_secret_key,
    algorithm=settings.jwt_algorithm,
    issuer=settings.jwt_issuer,
    audience=settings.jwt_audience,
)


async def get_current_user_id(user_id: str = Depends(_get_current_user_id_str)) -> uuid.UUID:
    return uuid.UUID(user_id)


# Gates `app/api/v1/internal_usage.py` — the admin-scoped routes consumed
# only by admin-service (Phase 10), same pattern as payment-service's
# `internal_*` routers.
get_admin_service_caller = build_admin_service_auth_dependency(
    expected_credential=settings.admin_service_credential
)

# Notification Platform project, Gate 6: gates `GET /internal/usage/
# threshold-check` — notification-service calling usage-service DIRECTLY
# for its scheduled "usage threshold reached" check, a plain unattended
# peer-service data read with no acting-admin concept (same reasoning as
# payment-service's `get_service_caller`, Gate 6).
get_service_caller = build_service_auth_dependency(expected_credential=settings.admin_service_credential)


def get_admin_purge_service(db: AsyncSession = Depends(get_db)) -> AdminPurgeService:
    """Sendlo V1.1.3 account-deletion purge (admin-service saga step)."""
    return AdminPurgeService(session=db, redis_client=redis_client)
