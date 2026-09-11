"""End-to-end HTTP tests for GAP-5, owner-facing catalog discovery
(`GET /api/v1/review/catalog`), against the real app + Postgres/Redis.

Also proves the adoption-compatibility claim directly: the ids this
endpoint returns are accepted, unmodified, by the pre-existing
`niche_id` (business update) and `enabled_service_ids` (service adoption)
endpoints — not merely asserted in a docstring.
"""

import asyncio
import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.repositories.catalog_repository import CatalogRepository
from sendlo_shared.security import create_access_token


def _auth(user_id) -> dict:
    s = get_settings()
    tok = create_access_token(
        subject=str(user_id),
        secret_key=s.jwt_secret_key,
        algorithm=s.jwt_algorithm,
        session_id=str(uuid.uuid4()),
        issuer=s.jwt_issuer,
        audience=s.jwt_audience,
    )
    return {"Authorization": f"Bearer {tok}"}


def _seed() -> dict:
    async def _impl() -> dict:
        async with database.session_scope() as session:
            catalog = CatalogRepository(session)
            active_niche = await catalog.create_niche(
                slug=f"gap5-active-{uuid.uuid4().hex[:8]}", name="GAP-5 Active Niche"
            )
            svc1 = await catalog.create_service(
                niche_id=active_niche.id, slug="svc-a", name="Service A", description="desc a", position=1
            )
            svc2 = await catalog.create_service(
                niche_id=active_niche.id, slug="svc-b", name="Service B", description=None, position=0
            )
            inactive_niche = await catalog.create_niche(
                slug=f"gap5-inactive-{uuid.uuid4().hex[:8]}", name="GAP-5 Inactive Niche"
            )
            inactive_niche.is_active = False
            inactive_service_under_active = await catalog.create_service(
                niche_id=active_niche.id, slug="svc-c-inactive", name="Service C", description=None, position=2
            )
            inactive_service_under_active.is_active = False
            out = {
                "active_niche_id": str(active_niche.id),
                "svc1_id": str(svc1.id),
                "svc2_id": str(svc2.id),
                "inactive_niche_id": str(inactive_niche.id),
                "inactive_service_id": str(inactive_service_under_active.id),
                "user_id": str(uuid.uuid4()),
            }
        await database.dispose()
        return out

    return asyncio.run(_impl())


@pytest.fixture(scope="module")
def seed() -> dict:
    return _seed()


def _niche(body, niche_id) -> dict | None:
    return next((n for n in body["niches"] if n["id"] == niche_id), None)


def test_active_only_by_default(seed):
    with TestClient(app) as client:
        r = client.get("/api/v1/review/catalog", headers=_auth(seed["user_id"]))
        assert r.status_code == 200, r.text
        body = r.json()["data"]
        assert _niche(body, seed["inactive_niche_id"]) is None
        active = _niche(body, seed["active_niche_id"])
        assert active is not None
        service_ids = {s["id"] for s in active["services"]}
        assert seed["svc1_id"] in service_ids
        assert seed["svc2_id"] in service_ids
        assert seed["inactive_service_id"] not in service_ids  # inactive service filtered out


def test_stable_ordering_by_position_then_name(seed):
    with TestClient(app) as client:
        body = client.get("/api/v1/review/catalog", headers=_auth(seed["user_id"])).json()["data"]
        active = _niche(body, seed["active_niche_id"])
        ids_in_order = [s["id"] for s in active["services"]]
        # svc2 (position 0) must come before svc1 (position 1).
        assert ids_in_order.index(seed["svc2_id"]) < ids_in_order.index(seed["svc1_id"])


def test_include_inactive_reveals_the_inactive_niche_and_service(seed):
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/catalog", params={"include_inactive": "true"}, headers=_auth(seed["user_id"])
        )
        assert r.status_code == 200
        body = r.json()["data"]
        inactive = _niche(body, seed["inactive_niche_id"])
        assert inactive is not None
        assert inactive["is_active"] is False
        active = _niche(body, seed["active_niche_id"])
        service_ids = {s["id"] for s in active["services"]}
        assert seed["inactive_service_id"] in service_ids


def test_service_fields_match_actual_columns(seed):
    with TestClient(app) as client:
        body = client.get("/api/v1/review/catalog", headers=_auth(seed["user_id"])).json()["data"]
        active = _niche(body, seed["active_niche_id"])
        svc = next(s for s in active["services"] if s["id"] == seed["svc1_id"])
        assert svc["slug"] == "svc-a"
        assert svc["name"] == "Service A"
        assert svc["description"] == "desc a"
        assert svc["position"] == 1
        assert svc["is_active"] is True
        # No question-set / generation internals leaked.
        assert "question_set" not in svc
        assert "generation_provider" not in svc


def test_unauthenticated_is_401():
    with TestClient(app) as client:
        r = client.get("/api/v1/review/catalog")
        assert r.status_code == 401


def test_malformed_token_is_401():
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/catalog", headers={"Authorization": "Bearer not-a-real-jwt"}
        )
        assert r.status_code == 401


def test_no_mutation_route_exists_on_the_console_catalog_path():
    with TestClient(app) as client:
        # Not even a 401 gate exists for a write here — the route simply
        # isn't registered (this surface is read-only by construction).
        r = client.put("/api/v1/review/catalog", json={})
        assert r.status_code in (404, 405)


# ----------------------------------------------------------------------
# Adoption compatibility: ids from catalog GET are exactly what the
# pre-existing niche_id / enabled_service_ids endpoints accept.
# ----------------------------------------------------------------------
def test_catalog_niche_id_is_accepted_by_business_update(seed):
    with TestClient(app) as client:
        create = client.post(
            "/api/v1/review/businesses",
            json={"name": "Adoption Test Biz"},
            headers=_auth(seed["user_id"]),
        )
        assert create.status_code == 200, create.text
        business_id = create.json()["data"]["id"]

        update = client.patch(
            f"/api/v1/review/businesses/{business_id}",
            json={"niche_id": seed["active_niche_id"]},
            headers=_auth(seed["user_id"]),
        )
        assert update.status_code == 200, update.text
        assert update.json()["data"]["niche_id"] == seed["active_niche_id"]


def test_catalog_service_ids_are_accepted_by_service_adoption(seed):
    with TestClient(app) as client:
        create = client.post(
            "/api/v1/review/businesses",
            json={"name": "Adoption Test Biz 2", "niche_id": seed["active_niche_id"]},
            headers=_auth(seed["user_id"]),
        )
        business_id = create.json()["data"]["id"]

        set_services = client.put(
            f"/api/v1/review/businesses/{business_id}/services",
            json={"enabled_service_ids": [seed["svc1_id"], seed["svc2_id"]]},
            headers=_auth(seed["user_id"]),
        )
        assert set_services.status_code == 200, set_services.text
        enabled = {s["id"] for s in set_services.json()["data"]["services"] if s["is_enabled"]}
        assert enabled == {seed["svc1_id"], seed["svc2_id"]}
