"""FastAPI dependency wiring for analytics-service's routes.

Platform analytics routes have no admin/role dependency — see
`app/api/v1/platform_analytics.py`'s module docstring for why platform
analytics intentionally has no authorization layer of its own in this
service (Analytics Platform, Phase 1 review: owned by the future Admin
Panel, not built here). The one exception (Sendlo V1.1.3) is the
account-deletion purge route, gated by `get_admin_service_caller` below.
"""

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.redis import redis_client
from app.db.session import get_db
from app.repositories.daily_metrics_repository import DailyMetricsRepository
from sendlo_shared.redis import build_rate_limit_dependency
from app.services.admin_purge_service import AdminPurgeService
from sendlo_shared.security import build_admin_service_auth_dependency
from sendlo_shared.security.dependencies import build_current_user_id_dependency

settings = get_settings()

get_current_user_id = build_current_user_id_dependency(
    secret_key=settings.jwt_secret_key,
    algorithm=settings.jwt_algorithm,
    issuer=settings.jwt_issuer,
    audience=settings.jwt_audience,
)

client_event_rate_limit = build_rate_limit_dependency(
    redis_client,
    limit=settings.client_event_rate_limit_per_minute,
    window_seconds=60,
    scope="analytics-client-events",
)


def get_metrics_repo(db: AsyncSession = Depends(get_db)) -> DailyMetricsRepository:
    return DailyMetricsRepository(db)


# Sendlo V1.1.3: the account-deletion purge route is the first admin-service
# -> analytics-service call. Same shared-credential dependency every other
# service's `/internal/*` routes use.
get_admin_service_caller = build_admin_service_auth_dependency(expected_credential=settings.admin_service_credential)


def get_admin_purge_service(db: AsyncSession = Depends(get_db)) -> AdminPurgeService:
    return AdminPurgeService(session=db)
