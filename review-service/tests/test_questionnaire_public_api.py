"""End-to-end HTTP tests for the RC-2 public questionnaire surface
(`/api/v1/r/{public_token}/...`) and the console / internal boundaries,
against the real app + real Postgres/Redis. Same seeding posture as RC-1's
`test_public_collector_api.py` (own `asyncio.run` loop, dispose the shared
engine before opening a `TestClient`).
"""

import asyncio
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient

from app.api.deps import questionnaire_rate_limit
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.repositories.review_session_repository import ReviewSessionRepository
from app.services.tokens import new_session_token
from sendlo_shared.redis import RedisClient, build_rate_limit_dependency
from sendlo_shared.security import create_access_token
from sendlo_shared.utils import utcnow
from tests._rc2_helpers import seed_beauty_salon, seed_business_ready
from tests.redis_test_utils import isolated_redis_url


def _auth(user_id: uuid.UUID) -> dict:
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


def _admin_headers() -> dict:
    return {
        "Authorization": f"Bearer {get_settings().admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": "admin-9",
    }


def _seed(*, rating: int = 5) -> dict:
    async def _impl() -> dict:
        async with database.session_scope() as session:
            niche, services = await seed_beauty_salon(session)
            biz, loc, campaign = await seed_business_ready(
                session,
                niche_id=niche.id,
                enabled_service_ids=[services["haircut"].id, services["nails"].id],
            )
            repo = ReviewSessionRepository(session)
            rs = await repo.create(
                campaign_id=campaign.id,
                session_token=new_session_token(),
                expires_at=utcnow() + timedelta(hours=24),
                device=None,
                referrer=None,
                ip_hash=None,
            )
            from app.models.enums import ReviewRoute

            await repo.apply_rating(
                rs,
                rating=rating,
                route=ReviewRoute.GOOGLE if rating >= 4 else ReviewRoute.PRIVATE,
                rated_at=utcnow(),
            )
            out = {
                "public_token": campaign.public_token,
                "session_token": rs.session_token,
                "haircut_id": str(services["haircut"].id),
                "nails_id": str(services["nails"].id),
                "user_id": str(biz.user_id),
                "business_id": str(biz.id),
            }
        await database.dispose()
        return out

    return asyncio.run(_impl())


def test_public_questionnaire_flow_end_to_end():
    seed = _seed()
    token = seed["public_token"]
    with TestClient(app) as client:
        svc_resp = client.get(f"/api/v1/r/{token}/services")
        assert svc_resp.status_code == 200, svc_resp.text
        slugs = {s["slug"] for s in svc_resp.json()["data"]["services"]}
        assert slugs == {"haircut", "nails"}

        sel = client.post(
            f"/api/v1/r/{token}/services",
            json={"session_token": seed["session_token"], "service_ids": [seed["haircut_id"]]},
        )
        assert sel.status_code == 200, sel.text
        assert sel.json()["data"]["state"] == "SERVICE_SELECTED"

        q = client.get(
            f"/api/v1/r/{token}/questionnaire", params={"session_token": seed["session_token"]}
        )
        assert q.status_code == 200, q.text
        questions = q.json()["data"]["questions"]
        assert questions, "expected haircut questions"

        answers = []
        for item in questions:
            if not item["is_required"]:
                continue
            if item["kind"] == "TEXT":
                answers.append({"question_id": item["id"], "text": "Loved it"})
            else:
                answers.append({"question_id": item["id"], "option_ids": [item["options"][0]["id"]]})

        ans = client.post(
            f"/api/v1/r/{token}/answers",
            json={"session_token": seed["session_token"], "answers": answers},
        )
        assert ans.status_code == 200, ans.text
        assert ans.json()["data"]["state"] == "ANSWERING"
        assert ans.json()["data"]["required_remaining"] == 0

        done = client.post(
            f"/api/v1/r/{token}/questionnaire/complete",
            json={"session_token": seed["session_token"]},
        )
        assert done.status_code == 200, done.text
        body = done.json()["data"]
        assert body["state"] == "QUESTIONNAIRE_COMPLETED"
        assert body["already_complete"] is False
        assert body["google_review_url"] == "https://g.page/skyra"


def test_low_rating_session_is_409_on_service_selection():
    seed = _seed(rating=2)
    with TestClient(app) as client:
        r = client.post(
            f"/api/v1/r/{seed['public_token']}/services",
            json={"session_token": seed["session_token"], "service_ids": [seed["haircut_id"]]},
        )
        assert r.status_code == 409, r.text


def test_public_questionnaire_routes_require_no_jwt():
    seed = _seed()
    with TestClient(app) as client:
        # No Authorization header -> still 200 (public surface).
        assert client.get(f"/api/v1/r/{seed['public_token']}/services").status_code == 200


def test_public_questionnaire_surface_is_ip_rate_limited():
    """Behavioural: the shared questionnaire limiter enforces a per-IP cap.
    Overridden with a tiny limit against an isolated Redis DB + unique
    scope so it neither depends on the production limit nor pollutes
    another test's counter."""
    seed = _seed()
    strict = build_rate_limit_dependency(
        RedisClient(isolated_redis_url()),
        limit=2,
        window_seconds=60,
        scope=f"rl-q-{uuid.uuid4().hex}",
    )
    app.dependency_overrides[questionnaire_rate_limit] = strict
    try:
        with TestClient(app) as client:
            codes = [
                client.get(f"/api/v1/r/{seed['public_token']}/services").status_code
                for _ in range(3)
            ]
    finally:
        app.dependency_overrides.pop(questionnaire_rate_limit, None)
    assert codes[:2] == [200, 200]
    assert codes[2] == 429


def test_unknown_token_is_404_on_services():
    with TestClient(app) as client:
        assert client.get("/api/v1/r/nope-not-real/services").status_code == 404


def test_console_business_services_and_niche_update():
    seed = _seed()
    user_id = uuid.UUID(seed["user_id"])
    with TestClient(app) as client:
        # The seeded business already has a niche + two enabled services.
        listing = client.get(
            f"/api/v1/review/businesses/{seed['business_id']}/services", headers=_auth(user_id)
        )
        assert listing.status_code == 200, listing.text
        data = listing.json()["data"]
        assert data["niche_id"] is not None
        enabled = {s["slug"] for s in data["services"] if s["is_enabled"]}
        assert enabled == {"haircut", "nails"}

        # A different user cannot see it.
        other = client.get(
            f"/api/v1/review/businesses/{seed['business_id']}/services",
            headers=_auth(uuid.uuid4()),
        )
        assert other.status_code == 404

        # Narrow to one service.
        put = client.put(
            f"/api/v1/review/businesses/{seed['business_id']}/services",
            headers=_auth(user_id),
            json={"enabled_service_ids": [seed["haircut_id"]]},
        )
        assert put.status_code == 200, put.text
        assert {s["slug"] for s in put.json()["data"]["services"] if s["is_enabled"]} == {"haircut"}


def test_internal_catalog_upsert_requires_credential():
    payload = {
        "niche": {"slug": "gym", "name": "Gym"},
        "services": [
            {
                "slug": "personal-training",
                "name": "Personal Training",
                "question_set": {
                    "name": "PT",
                    "questions": [{"kind": "TEXT", "prompt": "How was your session?"}],
                },
            }
        ],
    }
    with TestClient(app) as client:
        assert client.put("/api/v1/internal/review/catalog", json=payload).status_code == 401
        ok = client.put("/api/v1/internal/review/catalog", json=payload, headers=_admin_headers())
        assert ok.status_code == 200, ok.text
        assert ok.json()["data"]["niche"]["slug"] == "gym"
