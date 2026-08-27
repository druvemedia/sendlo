"""Aggregates all whatsapp-service API routers under a single `api_router`.

Every route is nested under `/whatsapp/*` (see each router's own paths) so
Nginx can route the whole service by one prefix (`/api/v1/whatsapp`) without
colliding with any other service's routes — see infra/nginx/conf.d/sendlo.conf.

Phase 1A only mounts the manual-connection accounts router. Webhook
ingestion stays in webhook-service (never mounted here); the inbox/message
API is a later phase.
"""

from fastapi import APIRouter

from app.api.v1.accounts import router as accounts_router

api_router = APIRouter()
api_router.include_router(accounts_router, tags=["whatsapp-accounts"])
