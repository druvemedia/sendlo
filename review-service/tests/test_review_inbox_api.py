"""End-to-end HTTP tests for GAP-3, the owner reviews / private-feedback
inbox (`GET /api/v1/review/reviews`, `GET /api/v1/review/feedback`)
against the real app + Postgres/Redis. Same seeding posture as the RC-6
analytics API tests (own `asyncio.run` loop, dispose the shared engine
before opening a `TestClient`).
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
from tests._gap345_helpers import drive_to_private_feedback
from tests._rc2_helpers import seed_beauty_salon, seed_business_ready
from tests._rc6_helpers import drive_full

# Fields legitimately exposed by this endpoint (the review/feedback text
# itself IS the feature) are excluded from this scan; everything else that
# must never appear is checked.
_FORBIDDEN_SUBSTRINGS = [
    "customer_words",
    "text_value",
    "input_snapshot",
    "ip_hash",
    "session_token",
    "public_token",
    "referrer",
    "device",
    "correlation_id",
    "generation_input",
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
            owner_a = uuid.uuid4()
            owner_b = uuid.uuid4()
            niche, services = await seed_beauty_salon(session)
            biz_a, loc_a, camp_a = await seed_business_ready(
                session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id], user_id=owner_a
            )
            biz_b, loc_b, camp_b = await seed_business_ready(
                session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id], user_id=owner_b
            )

            # Owner A: one full 5-star redirected review, one 2-star private feedback.
            review_session = await drive_full(
                session, camp_a, service_ids=[services["haircut"].id], rating=5, stop_after="redirected"
            )
            feedback_session = await drive_to_private_feedback(session, camp_a, rating=2)

            # Owner B: a review of their own, never visible to owner A.
            await drive_full(
                session, camp_b, service_ids=[services["haircut"].id], rating=4, stop_after="collected"
            )

            out = {
                "owner_a": str(owner_a),
                "owner_b": str(owner_b),
                "business_a": str(biz_a.id),
                "business_b": str(biz_b.id),
                "location_a": str(loc_a.id),
                "campaign_a": str(camp_a.id),
                "review_session_id": str(review_session.id),
                "feedback_session_id": str(feedback_session.id),
                "service_id": str(services["haircut"].id),
            }
        await database.dispose()
        return out

    return asyncio.run(_impl())


def _scan(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert not any(bad in str(k) for bad in _FORBIDDEN_SUBSTRINGS), f"forbidden key {k}"
            _scan(v)
    elif isinstance(obj, list):
        for v in obj:
            _scan(v)
    elif isinstance(obj, str):
        assert not any(bad in obj for bad in _FORBIDDEN_SUBSTRINGS), f"forbidden value {obj!r}"


@pytest.fixture(scope="module")
def seed() -> dict:
    return _seed()


# ----------------------------------------------------------------------
# Content / shape
# ----------------------------------------------------------------------
def test_reviews_endpoint_returns_google_branch_activity_with_expected_fields(seed):
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/reviews",
            params={"business_id": seed["business_a"]},
            headers=_auth(seed["owner_a"]),
        )
        assert r.status_code == 200, r.text
        body = r.json()
        items = body["data"]
        assert len(items) == 1
        item = items[0]
        assert item["session_id"] == seed["review_session_id"]
        assert item["rating"] == 5
        assert item["submission_status"] == "REVIEW_COLLECTED"
        assert item["google_redirect"]["redirected"] is True
        assert item["google_redirect"]["copied"] is True
        assert item["services_selected"][0]["service_id"] == seed["service_id"]
        # drive_full(..., stop_after="redirected") runs generation + copy +
        # redirect, so a current SUCCEEDED attempt exists by this point.
        assert item["generation_status"] == "SUCCEEDED"
        assert item["generated_text"]
        assert body["metadata"]["total"] == 1
        assert body["metadata"]["page"] == 1
        _scan(body)


def test_feedback_endpoint_returns_private_branch_activity_with_expected_fields(seed):
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/feedback",
            params={"business_id": seed["business_a"]},
            headers=_auth(seed["owner_a"]),
        )
        assert r.status_code == 200, r.text
        items = r.json()["data"]
        assert len(items) == 1
        item = items[0]
        assert item["session_id"] == seed["feedback_session_id"]
        assert item["rating"] == 2
        assert item["submission_status"] == "PRIVATE_FEEDBACK_SUBMITTED"
        assert "wait was much longer" in item["feedback_text"]
        assert "services_selected" not in item  # PRIVATE branch never selects services
        _scan(r.json())


# ----------------------------------------------------------------------
# Tenant isolation / IDOR
# ----------------------------------------------------------------------
def test_owner_cannot_read_another_business_inbox(seed):
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/reviews",
            params={"business_id": seed["business_b"]},
            headers=_auth(seed["owner_a"]),
        )
        assert r.status_code == 404


def test_owner_b_sees_only_their_own_review(seed):
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/reviews",
            params={"business_id": seed["business_b"]},
            headers=_auth(seed["owner_b"]),
        )
        assert r.status_code == 200
        items = r.json()["data"]
        assert len(items) == 1
        assert items[0]["session_id"] != seed["review_session_id"]
        # Owner B's session stopped at "collected" — no generation attempt yet.
        assert items[0]["generation_status"] is None
        assert items[0]["generated_text"] is None
        assert items[0]["google_redirect"]["copied"] is False
        assert items[0]["google_redirect"]["redirected"] is False


def test_unknown_business_is_404(seed):
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/reviews",
            params={"business_id": str(uuid.uuid4())},
            headers=_auth(seed["owner_a"]),
        )
        assert r.status_code == 404


def test_campaign_not_under_business_is_404(seed):
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/reviews",
            params={"business_id": seed["business_a"], "campaign_id": str(uuid.uuid4())},
            headers=_auth(seed["owner_a"]),
        )
        assert r.status_code == 404


def test_location_not_under_business_is_404(seed):
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/reviews",
            params={"business_id": seed["business_a"], "location_id": str(uuid.uuid4())},
            headers=_auth(seed["owner_a"]),
        )
        assert r.status_code == 404


def test_correct_campaign_filter_returns_the_row(seed):
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/reviews",
            params={"business_id": seed["business_a"], "campaign_id": seed["campaign_a"]},
            headers=_auth(seed["owner_a"]),
        )
        assert r.status_code == 200
        assert len(r.json()["data"]) == 1


# ----------------------------------------------------------------------
# Auth
# ----------------------------------------------------------------------
def test_unauthenticated_reviews_is_401(seed):
    with TestClient(app) as client:
        r = client.get("/api/v1/review/reviews", params={"business_id": seed["business_a"]})
        assert r.status_code == 401


def test_malformed_token_is_401(seed):
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/reviews",
            params={"business_id": seed["business_a"]},
            headers={"Authorization": "Bearer not-a-real-jwt"},
        )
        assert r.status_code == 401


def test_unauthenticated_feedback_is_401(seed):
    with TestClient(app) as client:
        r = client.get("/api/v1/review/feedback", params={"business_id": seed["business_a"]})
        assert r.status_code == 401


# ----------------------------------------------------------------------
# Filters / validation
# ----------------------------------------------------------------------
def test_rating_filter_matches(seed):
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/reviews",
            params={"business_id": seed["business_a"], "rating": 5},
            headers=_auth(seed["owner_a"]),
        )
        assert r.status_code == 200
        assert len(r.json()["data"]) == 1

        r2 = client.get(
            "/api/v1/review/reviews",
            params={"business_id": seed["business_a"], "rating": 4},
            headers=_auth(seed["owner_a"]),
        )
        assert r2.status_code == 200
        assert r2.json()["data"] == []


def test_rating_out_of_domain_is_422_for_reviews(seed):
    with TestClient(app) as client:
        # 2 is a PRIVATE-branch rating; /reviews only accepts 4-5.
        r = client.get(
            "/api/v1/review/reviews",
            params={"business_id": seed["business_a"], "rating": 2},
            headers=_auth(seed["owner_a"]),
        )
        assert r.status_code == 422


def test_rating_out_of_domain_is_422_for_feedback(seed):
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/feedback",
            params={"business_id": seed["business_a"], "rating": 5},
            headers=_auth(seed["owner_a"]),
        )
        assert r.status_code == 422


def test_invalid_date_range_is_422(seed):
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/reviews",
            params={
                "business_id": seed["business_a"],
                "date_from": "2026-01-10",
                "date_to": "2026-01-01",
            },
            headers=_auth(seed["owner_a"]),
        )
        assert r.status_code == 422


def test_date_range_excludes_out_of_window_rows(seed):
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/reviews",
            params={
                "business_id": seed["business_a"],
                "date_from": "2000-01-01",
                "date_to": "2000-01-02",
            },
            headers=_auth(seed["owner_a"]),
        )
        assert r.status_code == 200
        assert r.json()["data"] == []


# ----------------------------------------------------------------------
# Pagination
# ----------------------------------------------------------------------
def test_pagination_bounds_page_size(seed):
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/reviews",
            params={"business_id": seed["business_a"], "page_size": 1, "page": 1},
            headers=_auth(seed["owner_a"]),
        )
        assert r.status_code == 200
        assert len(r.json()["data"]) == 1
        assert r.json()["metadata"]["total"] == 1

        # page 2 of a 1-item result set is empty, not an error.
        r2 = client.get(
            "/api/v1/review/reviews",
            params={"business_id": seed["business_a"], "page_size": 1, "page": 2},
            headers=_auth(seed["owner_a"]),
        )
        assert r2.status_code == 200
        assert r2.json()["data"] == []


def test_oversized_page_size_is_422(seed):
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/reviews",
            params={"business_id": seed["business_a"], "page_size": 10000},
            headers=_auth(seed["owner_a"]),
        )
        assert r.status_code == 422


def test_zero_or_negative_page_is_422(seed):
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/reviews",
            params={"business_id": seed["business_a"], "page": 0},
            headers=_auth(seed["owner_a"]),
        )
        assert r.status_code == 422


# ----------------------------------------------------------------------
# Empty business
# ----------------------------------------------------------------------
def test_business_with_no_activity_returns_200_empty():
    async def _impl():
        async with database.session_scope() as session:
            owner = uuid.uuid4()
            niche, services = await seed_beauty_salon(session)
            biz, _loc, _camp = await seed_business_ready(
                session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id], user_id=owner
            )
            out = {"owner": str(owner), "business": str(biz.id)}
        await database.dispose()
        return out

    seed = asyncio.run(_impl())
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/review/reviews",
            params={"business_id": seed["business"]},
            headers=_auth(seed["owner"]),
        )
        assert r.status_code == 200
        assert r.json()["data"] == []
        assert r.json()["metadata"]["total"] == 0

        r2 = client.get(
            "/api/v1/review/feedback",
            params={"business_id": seed["business"]},
            headers=_auth(seed["owner"]),
        )
        assert r2.status_code == 200
        assert r2.json()["data"] == []
