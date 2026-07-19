"""Factory that builds a consistently-configured FastAPI app for every service.

Each service's `main.py` should be a thin wrapper:

    from sendlo_shared.app_factory import create_app
    from app.core.config import get_settings
    from app.api.router import api_router

    settings = get_settings()
    app = create_app(settings=settings, api_router=api_router, health_check=my_health_check)

This guarantees `/health`, `/docs`, `/openapi.json`, CORS, security headers,
request logging, API versioning, and centralized exception handling are
identical across every service without copy-pasting.
"""

from collections.abc import Awaitable, Callable

from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from sendlo_shared.config import BaseServiceSettings
from sendlo_shared.exceptions import register_exception_handlers
from sendlo_shared.metrics import configure_metrics
from sendlo_shared.middleware import RequestContextLogMiddleware, SecurityHeadersMiddleware
from sendlo_shared.responses import success_response
from sendlo_shared.tracing import configure_tracing

API_PREFIX = "/api/v1"

HealthCheck = Callable[[], Awaitable[dict[str, bool]]]


def create_app(
    *,
    settings: BaseServiceSettings,
    api_router: APIRouter,
    health_check: HealthCheck | None = None,
    lifespan: Callable | None = None,
) -> FastAPI:
    """Build and return a fully configured FastAPI application.

    Args:
        settings: The service's settings instance (extends `BaseServiceSettings`).
        api_router: The service's aggregated API router, mounted under `/api/v1`.
        health_check: Optional async callable returning a dict of dependency
            name -> is_healthy, merged into the `/health` response.
        lifespan: Optional FastAPI lifespan context manager for startup/shutdown
            (connecting/disconnecting DB, Redis, RabbitMQ, etc.).
    """
    if settings.enable_tracing:
        configure_tracing(settings.service_name)
    if settings.enable_metrics:
        configure_metrics(settings.service_name)

    app = FastAPI(
        title=settings.service_name,
        debug=settings.debug,
        docs_url="/docs",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(RequestContextLogMiddleware)

    register_exception_handlers(app)

    @app.get("/health", tags=["health"])
    async def health() -> dict:
        """Liveness/readiness probe. Checks downstream dependencies if provided.

        Deliberately not versioned/prefixed under `/api/v1` — orchestrators
        (Kubernetes, load balancers) probe a stable, well-known path.
        """
        dependencies: dict[str, bool] = {}
        if health_check is not None:
            dependencies = await health_check()

        overall_healthy = all(dependencies.values()) if dependencies else True
        return success_response(
            message="ok" if overall_healthy else "degraded",
            data={
                "status": "healthy" if overall_healthy else "degraded",
                "service": settings.service_name,
                "version": settings.version,
                "environment": settings.environment,
                "dependencies": {
                    name: "healthy" if is_healthy else "unhealthy"
                    for name, is_healthy in dependencies.items()
                },
            },
        )

    app.include_router(api_router, prefix=API_PREFIX)

    return app
