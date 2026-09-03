"""Aggregates all review-service API routers under a single `api_router`,
mounted at `/api/v1` by `create_app()`.

Three surfaces, deliberately separate:

  - console  — `/api/v1/review/*`   — creator JWT, on Nginx's catch-all vhost
  - public   — `/api/v1/r/*`        — no auth, IP rate-limited, on the
                                      `sendlo.one` vhost
  - internal — `/api/v1/internal/*` — ADMIN_SERVICE_CREDENTIAL, NO Nginx
                                      location (internal network only)
"""

from fastapi import APIRouter

from app.api.v1.console.business_context import router as console_business_context_router
from app.api.v1.console.businesses import router as console_businesses_router
from app.api.v1.console.campaigns import router as console_campaigns_router
from app.api.v1.console.locations import router as console_locations_router
from app.api.v1.internal.business_context import router as internal_business_context_router
from app.api.v1.public.collector import router as public_collector_router

api_router = APIRouter()

# --- Console (creator JWT) ---
api_router.include_router(console_businesses_router, tags=["review-businesses"])
api_router.include_router(console_locations_router, tags=["review-locations"])
api_router.include_router(console_campaigns_router, tags=["review-campaigns"])
api_router.include_router(console_business_context_router, tags=["review-business-context"])

# --- Public collector (no auth, IP rate-limited) ---
api_router.include_router(public_collector_router, tags=["review-public"])

# --- Internal (admin-service credential, no public Nginx location) ---
api_router.include_router(internal_business_context_router, tags=["internal-admin"])
