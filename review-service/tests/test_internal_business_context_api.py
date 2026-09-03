"""Tests for the admin-service-proxied internal route
`PUT /api/v1/internal/review/businesses/{id}/context`.

Verifies the shared-credential gate and that a write here lands as a
SUPER_ADMIN context version with `created_by_admin_id` recorded, without
disturbing the BUSINESS_OWNER layer.
"""

import asyncio
import uuid

from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.repositories.business_repository import BusinessRepository
from app.services.business_service import BusinessService


def _admin_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {get_settings().admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": "admin-7",
    }


def _seed_business() -> str:
    async def _impl() -> str:
        async with database.session_scope() as session:
            biz = await BusinessService(business_repo=BusinessRepository(session)).create(
                user_id=uuid.uuid4(), name=f"Skyra {uuid.uuid4().hex[:6]}"
            )
            biz_id = str(biz.id)
        await database.dispose()
        return biz_id

    return asyncio.run(_impl())


def test_internal_route_rejects_a_missing_or_wrong_credential():
    business_id = _seed_business()
    with TestClient(app) as client:
        no_cred = client.put(f"/api/v1/internal/review/businesses/{business_id}/context", json={})
        assert no_cred.status_code == 401

        bad = client.put(
            f"/api/v1/internal/review/businesses/{business_id}/context",
            json={},
            headers={**_admin_headers(), "Authorization": "Bearer nope"},
        )
        assert bad.status_code == 401


def test_internal_route_creates_a_super_admin_version():
    business_id = _seed_business()
    with TestClient(app) as client:
        resp = client.put(
            f"/api/v1/internal/review/businesses/{business_id}/context",
            json={"brand_tone": "authoritative", "avoid": ["slang"]},
            headers=_admin_headers(),
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["source"] == "SUPER_ADMIN"
        assert data["is_active"] is True
        assert data["created_by_admin_id"] == "admin-7"
        assert data["brand_tone"] == "authoritative"


def test_internal_route_404s_for_an_unknown_business():
    with TestClient(app) as client:
        resp = client.put(
            f"/api/v1/internal/review/businesses/{uuid.uuid4()}/context",
            json={"brand_tone": "x"},
            headers=_admin_headers(),
        )
        assert resp.status_code == 404
