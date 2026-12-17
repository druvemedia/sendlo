"""admin-service entrypoint.

Serves the Admin Panel's backend API only — admin authentication/RBAC, and
proxying reads/writes to the owning services (auth-service, payment-service)
plus analytics-service's `/platform-analytics/*`. Holds no shadow copy of
any other service's business data; its own schema is limited to
`admin_users`/`admin_roles`/`permissions`/`role_permissions`/
`admin_user_roles`/`admin_audit_log`.
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.router import api_router
from app.core.config import get_settings
from app.core.redis import redis_client
from app.db.session import database
from sendlo_shared.app_factory import create_app
from sendlo_shared.logging import configure_logging

settings = get_settings()
configure_logging(settings.service_name, settings.log_level, protect_credentials=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await redis_client.close()
    await database.dispose()


async def health_check() -> dict[str, bool]:
    return {
        "database": await database.check_connection(),
        "redis": await redis_client.check_connection(),
    }


app = create_app(
    settings=settings,
    api_router=api_router,
    health_check=health_check,
    lifespan=lifespan,
)
