"""Aggregates all auth-service API routers under a single `api_router`.

`internal_users_router` is mounted under `/internal`, not `/auth` — see its
own module docstring for why it's a fully separate trust domain from every
other route here. Nginx grants it no public location block (internal-only,
same as analytics-service's `/platform-analytics/*`)."""

from fastapi import APIRouter

from app.api.v1.auth import router as auth_router
from app.api.v1.internal_otp import router as internal_otp_router
from app.api.v1.internal_users import router as internal_users_router

api_router = APIRouter()
api_router.include_router(auth_router, prefix="/auth", tags=["auth"])
api_router.include_router(internal_users_router, prefix="/internal", tags=["internal-admin"])
api_router.include_router(internal_otp_router, prefix="/internal", tags=["internal-admin"])
