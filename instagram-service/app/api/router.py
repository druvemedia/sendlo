"""Aggregates all instagram-service API routers under a single `api_router`."""

from fastapi import APIRouter

from app.api.v1.media import router as media_router
from app.api.v1.oauth import router as oauth_router
from app.api.v1.status import router as status_router

api_router = APIRouter()
api_router.include_router(oauth_router, tags=["oauth"])
api_router.include_router(status_router, tags=["instagram"])
api_router.include_router(media_router, tags=["media"])

# Milestone 8 will mount the /send-dm router here, e.g.:
# from app.api.v1.dm import router as dm_router
# api_router.include_router(dm_router, tags=["dm"])
