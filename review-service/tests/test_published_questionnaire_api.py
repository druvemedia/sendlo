"""End-to-end HTTP tests for GAP-4, the owner published-questionnaire
preview (`GET /api/v1/review/businesses/{business_id}/services/{service_id}
/questionnaire`), against the real app + Postgres/Redis + template AI
generator (no external provider credentials needed — see
`questionnaire_ai_provider` default in `app/core/config.py`).

Exercises the actual publish/archive transaction semantics rather than
asserting against a mocked service: every DRAFT/PUBLISH/ARCHIVE
transition below goes through the real `QuestionnaireDraftService` via
HTTP, both on the admin (global template) and owner (business override)
surfaces.
"""

import asyncio
import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.repositories.business_repository import BusinessRepository
from app.repositories.catalog_repository import CatalogRepository
from app.services.business_service import BusinessService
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


def _admin() -> dict:
    return {
        "Authorization": f"Bearer {get_settings().admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": "admin-1",
    }


def _seed() -> dict:
    """A brand-new niche + service with NO catalog entries at all (built
    directly via `CatalogRepository`, bypassing `CatalogService.upsert_catalog`,
    which would auto-publish) — so there is genuinely no PUBLISHED version
    anywhere yet, and a business pointed at that niche."""

    async def _impl() -> dict:
        async with database.session_scope() as session:
            catalog = CatalogRepository(session)
            niche = await catalog.create_niche(slug=f"gap4-{uuid.uuid4().hex[:8]}", name="GAP-4 Niche")
            service = await catalog.create_service(
                niche_id=niche.id, slug="gap4-service", name="GAP-4 Service", description=None, position=0
            )
            other_niche = await catalog.create_niche(
                slug=f"gap4-other-{uuid.uuid4().hex[:8]}", name="GAP-4 Other Niche"
            )
            other_service = await catalog.create_service(
                niche_id=other_niche.id, slug="other-service", name="Other Service", description=None, position=0
            )
            user_id = uuid.uuid4()
            biz = await BusinessService(
                business_repo=BusinessRepository(session), catalog_repo=catalog
            ).create(user_id=user_id, name="GAP-4 Biz", niche_id=niche.id)
            other_user_id = uuid.uuid4()
            other_biz = await BusinessService(
                business_repo=BusinessRepository(session), catalog_repo=catalog
            ).create(user_id=other_user_id, name="Other Biz", niche_id=niche.id)
            out = {
                "user_id": str(user_id),
                "business_id": str(biz.id),
                "other_user_id": str(other_user_id),
                "other_business_id": str(other_biz.id),
                "service_id": str(service.id),
                "other_service_id": str(other_service.id),
            }
        await database.dispose()
        return out

    return asyncio.run(_impl())


_LIVE = "/api/v1/review/businesses/{business_id}/services/{service_id}/questionnaire"
_ADMIN_DRAFTS = "/api/v1/internal/review/catalog/services/{service_id}/questionnaire-drafts"
_OWNER_DRAFTS = "/api/v1/review/businesses/{business_id}/services/{service_id}/questionnaire-drafts"


@pytest.fixture(scope="module")
def seed() -> dict:
    return _seed()


def test_case_a_draft_only_no_live_questionnaire(seed):
    """A generated-but-never-published admin draft must NOT be returned as live."""
    with TestClient(app) as client:
        gen = client.post(
            _ADMIN_DRAFTS.format(service_id=seed["service_id"]),
            json={"objective": "test", "context": {}},
            headers=_admin(),
        )
        assert gen.status_code == 200, gen.text

        r = client.get(
            _LIVE.format(business_id=seed["business_id"], service_id=seed["service_id"]),
            headers=_auth(seed["user_id"]),
        )
        assert r.status_code == 404


def test_case_b_published_global_is_returned(seed):
    with TestClient(app) as client:
        drafts = client.get(
            _ADMIN_DRAFTS.format(service_id=seed["service_id"]), headers=_admin()
        ).json()["data"]["drafts"]
        version_id = drafts[0]["id"]
        pub = client.post(
            f"{_ADMIN_DRAFTS.format(service_id=seed['service_id'])}/{version_id}/publish",
            headers=_admin(),
        )
        assert pub.status_code == 200, pub.text

        r = client.get(
            _LIVE.format(business_id=seed["business_id"], service_id=seed["service_id"]),
            headers=_auth(seed["user_id"]),
        )
        assert r.status_code == 200, r.text
        body = r.json()["data"]
        assert body["status"] == "PUBLISHED"
        assert body["is_business_override"] is False
        assert body["question_count"] > 0
        assert len(body["questions"]) == body["question_count"]
        for q in body["questions"]:
            assert "id" in q and "kind" in q and "prompt" in q and "options" in q
        # No authoring internals leaked.
        assert "generation_provider" not in body
        assert "generation_input_snapshot" not in body


def test_case_c_draft_over_published_still_returns_published(seed):
    """Generating a new business-override DRAFT while the global stays
    PUBLISHED must not change what GET returns — it's still the older
    PUBLISHED (global) version."""
    with TestClient(app) as client:
        before = client.get(
            _LIVE.format(business_id=seed["business_id"], service_id=seed["service_id"]),
            headers=_auth(seed["user_id"]),
        ).json()["data"]

        gen = client.post(
            _OWNER_DRAFTS.format(business_id=seed["business_id"], service_id=seed["service_id"]),
            json={"objective": "business override"},
            headers=_auth(seed["user_id"]),
        )
        assert gen.status_code == 200, gen.text

        after = client.get(
            _LIVE.format(business_id=seed["business_id"], service_id=seed["service_id"]),
            headers=_auth(seed["user_id"]),
        ).json()["data"]
        assert after["id"] == before["id"]
        assert after["is_business_override"] is False


def test_case_d_publishing_business_draft_switches_to_the_override(seed):
    with TestClient(app) as client:
        drafts = client.get(
            _OWNER_DRAFTS.format(business_id=seed["business_id"], service_id=seed["service_id"]),
            headers=_auth(seed["user_id"]),
        ).json()["data"]["drafts"]
        version_id = drafts[0]["id"]
        pub = client.post(
            f"{_OWNER_DRAFTS.format(business_id=seed['business_id'], service_id=seed['service_id'])}/{version_id}/publish",
            headers=_auth(seed["user_id"]),
        )
        assert pub.status_code == 200, pub.text

        r = client.get(
            _LIVE.format(business_id=seed["business_id"], service_id=seed["service_id"]),
            headers=_auth(seed["user_id"]),
        )
        body = r.json()["data"]
        assert body["id"] == version_id
        assert body["is_business_override"] is True


def test_case_e_archived_version_is_never_returned(seed):
    """Publishing a SECOND business override archives the first — GET must
    return only the new one, never the archived predecessor."""
    with TestClient(app) as client:
        v1 = client.get(
            _LIVE.format(business_id=seed["business_id"], service_id=seed["service_id"]),
            headers=_auth(seed["user_id"]),
        ).json()["data"]

        gen2 = client.post(
            _OWNER_DRAFTS.format(business_id=seed["business_id"], service_id=seed["service_id"]),
            json={"objective": "second override"},
            headers=_auth(seed["user_id"]),
        )
        v2_id = gen2.json()["data"]["id"]
        pub2 = client.post(
            f"{_OWNER_DRAFTS.format(business_id=seed['business_id'], service_id=seed['service_id'])}/{v2_id}/publish",
            headers=_auth(seed["user_id"]),
        )
        assert pub2.status_code == 200, pub2.text

        r = client.get(
            _LIVE.format(business_id=seed["business_id"], service_id=seed["service_id"]),
            headers=_auth(seed["user_id"]),
        )
        body = r.json()["data"]
        assert body["id"] == v2_id
        assert body["id"] != v1["id"]
        assert body["version"] == v1["version"] + 1


def test_case_f_wrong_business_service_pair_is_404(seed):
    with TestClient(app) as client:
        # `other_service_id` belongs to a different niche than `business_id`.
        r = client.get(
            _LIVE.format(business_id=seed["business_id"], service_id=seed["other_service_id"]),
            headers=_auth(seed["user_id"]),
        )
        assert r.status_code == 404


def test_owner_cannot_read_another_owners_business_questionnaire(seed):
    with TestClient(app) as client:
        r = client.get(
            _LIVE.format(business_id=seed["other_business_id"], service_id=seed["service_id"]),
            headers=_auth(seed["user_id"]),
        )
        # `other_business_id` is owned by a different user than the caller.
        assert r.status_code == 404


def test_unauthenticated_is_401(seed):
    with TestClient(app) as client:
        r = client.get(_LIVE.format(business_id=seed["business_id"], service_id=seed["service_id"]))
        assert r.status_code == 401


def test_unknown_business_is_404(seed):
    with TestClient(app) as client:
        r = client.get(
            _LIVE.format(business_id=str(uuid.uuid4()), service_id=seed["service_id"]),
            headers=_auth(seed["user_id"]),
        )
        assert r.status_code == 404
