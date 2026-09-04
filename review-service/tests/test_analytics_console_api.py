"""End-to-end HTTP tests for the RC-6 owner analytics surface
(`GET /api/v1/review/analytics/*`) against the real app + Postgres/Redis.
Same seeding posture as RC-4/RC-5 (own `asyncio.run` loop, dispose the
shared engine before opening a `TestClient`; fresh Redis client per test so
the app lifespan shutdown stays healthy across contexts).
"""

import asyncio
import uuid

import pytest
from fastapi.testclient import TestClient

import app.api.deps as deps
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from sendlo_shared.redis import RedisClient
from sendlo_shared.security import create_access_token
from tests._rc2_helpers import seed_beauty_salon, seed_business_ready
from tests._rc6_helpers import drive_full

_FORBIDDEN_SUBSTRINGS = [
    "customer_words",
    "feedback_text",
    "text_value",
    "generated_text",
    "edited_text",
    "input_snapshot",
    "ip_hash",
    "session_token",
    "public_token",
    "google_review_url",
    "referrer",
    "device",
    "correlation_id",
]


@pytest.fixture(autouse=True)
def _fresh_redis(monkeypatch):
    fresh = RedisClient(get_settings().redis_url)
    monkeypatch.setattr("app.main.redis_client", fresh)
    monkeypatch.setattr(deps, "redis_client", fresh)
    yield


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
            user_id = uuid.uuid4()
            niche, services = await seed_beauty_salon(session)
            biz, loc, campaign = await seed_business_ready(
                session,
                niche_id=niche.id,
                enabled_service_ids=[services["haircut"].id, services["nails"].id],
                user_id=user_id,
            )
            await drive_full(session, campaign, service_ids=[services["haircut"].id], stop_after="redirected")
            await drive_full(session, campaign, service_ids=[services["haircut"].id], rating=2, stop_after="rated")
            out = {
                "user_id": str(user_id),
                "business_id": str(biz.id),
                "location_id": str(loc.id),
                "campaign_id": str(campaign.id),
            }
        await database.dispose()
        return out

    return asyncio.run(_impl())


_ENDPOINTS = [
    ("/api/v1/review/analytics/overview", {}),
    ("/api/v1/review/analytics/funnel", {}),
    ("/api/v1/review/analytics/campaigns", {}),
    ("/api/v1/review/analytics/timeseries", {"metric": "sessions_started"}),
    ("/api/v1/review/analytics/ratings", {}),
    ("/api/v1/review/analytics/services", {}),
]


def _scan(obj):
    """Recursively assert no forbidden key/substring appears anywhere."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert not any(bad in str(k) for bad in _FORBIDDEN_SUBSTRINGS), f"forbidden key {k}"
            _scan(v)
    elif isinstance(obj, list):
        for v in obj:
            _scan(v)
    elif isinstance(obj, str):
        assert not any(bad in obj for bad in _FORBIDDEN_SUBSTRINGS), f"forbidden value {obj!r}"


def test_all_endpoints_200_and_shape():
    seed = _seed()
    h = _auth(seed["user_id"])
    with TestClient(app) as client:
        for path, extra in _ENDPOINTS:
            r = client.get(path, params={"business_id": seed["business_id"], **extra}, headers=h)
            assert r.status_code == 200, (path, r.text)
            body = r.json()["data"]
            assert "date_from" in body and "date_to" in body
            _scan(r.json())

        ov = client.get("/api/v1/review/analytics/overview", params={"business_id": seed["business_id"]}, headers=h).json()["data"]
        assert ov["totals"]["sessions_started"] == 2
        assert ov["totals"]["google_redirected"] == 1
        assert ov["totals"]["rated_negative"] == 1

        ratings = client.get("/api/v1/review/analytics/ratings", params={"business_id": seed["business_id"]}, headers=h).json()["data"]
        assert ratings["negative"] == 1 and ratings["positive"] == 1


def test_requires_jwt():
    seed = _seed()
    with TestClient(app) as client:
        r = client.get("/api/v1/review/analytics/overview", params={"business_id": seed["business_id"]})
        assert r.status_code == 401


def test_other_users_business_is_404():
    seed = _seed()
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/analytics/overview",
            params={"business_id": seed["business_id"]},
            headers=_auth(uuid.uuid4()),
        )
        assert r.status_code == 404


def test_campaign_not_under_business_is_404():
    seed = _seed()
    h = _auth(seed["user_id"])
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/analytics/overview",
            params={"business_id": seed["business_id"], "campaign_id": str(uuid.uuid4())},
            headers=h,
        )
        assert r.status_code == 404
        # own campaign is fine
        ok = client.get(
            "/api/v1/review/analytics/funnel",
            params={"business_id": seed["business_id"], "campaign_id": seed["campaign_id"]},
            headers=h,
        )
        assert ok.status_code == 200


def test_date_range_validation():
    seed = _seed()
    h = _auth(seed["user_id"])
    with TestClient(app) as client:
        inverted = client.get(
            "/api/v1/review/analytics/overview",
            params={"business_id": seed["business_id"], "period": "custom",
                    "date_from": "2026-02-01", "date_to": "2026-01-01"},
            headers=h,
        )
        assert inverted.status_code == 422
        over_cap = client.get(
            "/api/v1/review/analytics/overview",
            params={"business_id": seed["business_id"], "period": "custom",
                    "date_from": "2000-01-01", "date_to": "2026-01-01"},
            headers=h,
        )
        assert over_cap.status_code == 422
        bad_period = client.get(
            "/api/v1/review/analytics/overview",
            params={"business_id": seed["business_id"], "period": "last_millennium"},
            headers=h,
        )
        assert bad_period.status_code == 422
        bad_metric = client.get(
            "/api/v1/review/analytics/timeseries",
            params={"business_id": seed["business_id"], "metric": "not_a_metric"},
            headers=h,
        )
        assert bad_metric.status_code == 422


def test_analytics_never_invokes_a_generator(monkeypatch):
    from app.services.ai.providers.template_review_generator import TemplateReviewGenerator

    calls = {"n": 0}
    real = TemplateReviewGenerator.generate

    async def _counting(self, *a, **k):
        calls["n"] += 1
        return await real(self, *a, **k)

    monkeypatch.setattr(TemplateReviewGenerator, "generate", _counting)

    seed = _seed()
    h = _auth(seed["user_id"])
    with TestClient(app) as client:
        for path, extra in _ENDPOINTS:
            client.get(path, params={"business_id": seed["business_id"], **extra}, headers=h)
    assert calls["n"] == 0
