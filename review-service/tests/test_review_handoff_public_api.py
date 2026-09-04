"""End-to-end HTTP tests for the RC-5 public copy / Google-redirect surface
(`/api/v1/r/{public_token}/review/{copy,redirect,handoff}`) against the
real app + real Postgres/Redis. Same seeding posture as RC-4 (own
`asyncio.run` loop, dispose the shared engine before opening a
`TestClient`). RC-5 endpoints use no generator, so none is injected.
"""

import asyncio
import uuid

import pytest
from fastapi.testclient import TestClient

import app.api.deps as deps
from app.api.deps import handoff_rate_limit
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from sendlo_shared.redis import RedisClient, build_rate_limit_dependency
from tests._rc2_helpers import seed_beauty_salon, seed_business_ready
from tests._rc4_helpers import drive_to_review_collected
from tests._rc5_helpers import drive_to_review_generated
from tests.redis_test_utils import isolated_redis_url


@pytest.fixture(autouse=True)
def _rc5_api_env(monkeypatch):
    """Fresh Redis client per test — the module singletons' pools are
    reused across TestClient event loops (both the DI one and the app
    lifespan's) and go stale. Patch both the source and the deps re-export.
    Also disable the per-IP handoff limiter (its cumulative counter across
    a whole test file would 429 later tests); the dedicated rate-limit test
    installs its own strict override."""
    fresh = RedisClient(get_settings().redis_url)
    # The app lifespan (`app/main.py`) closes its own `redis_client` on
    # shutdown; across many TestClient contexts the shared singleton's pool
    # goes stale and `close()` raises during `__exit__`. Point the lifespan
    # and the deps at a per-test client instead.
    monkeypatch.setattr("app.main.redis_client", fresh)
    monkeypatch.setattr(deps, "redis_client", fresh)
    app.dependency_overrides[handoff_rate_limit] = lambda: None
    yield
    app.dependency_overrides.pop(handoff_rate_limit, None)


def _seed(*, generated: bool = True, private: bool = False, google_url: bool = True) -> dict:
    async def _impl() -> dict:
        async with database.session_scope() as session:
            niche, services = await seed_beauty_salon(session)
            biz, loc, campaign = await seed_business_ready(
                session,
                niche_id=niche.id,
                enabled_service_ids=[services["haircut"].id, services["nails"].id],
            )
            if not google_url:
                loc.google_review_url = None
                await session.flush()
            if private:
                from datetime import timedelta

                from app.models.enums import ReviewRoute
                from app.repositories.review_session_repository import ReviewSessionRepository
                from app.services.tokens import new_session_token
                from sendlo_shared.utils import utcnow

                repo = ReviewSessionRepository(session)
                rs = await repo.create(
                    campaign_id=campaign.id,
                    session_token=new_session_token(),
                    expires_at=utcnow() + timedelta(hours=24),
                    device=None,
                    referrer=None,
                    ip_hash=None,
                )
                await repo.apply_rating(rs, rating=2, route=ReviewRoute.PRIVATE, rated_at=utcnow())
            elif generated:
                rs = await drive_to_review_generated(
                    session, campaign, service_ids=[services["haircut"].id]
                )
            else:
                rs = await drive_to_review_collected(
                    session, campaign, service_ids=[services["haircut"].id]
                )
            out = {"public_token": campaign.public_token, "session_token": rs.session_token}
        await database.dispose()
        return out

    return asyncio.run(_impl())


# ----------------------------------------------------------------------
# Happy path
# ----------------------------------------------------------------------
def test_copy_redirect_handoff_flow():
    seed = _seed()
    t = seed["public_token"]
    with TestClient(app) as client:
        cp = client.post(f"/api/v1/r/{t}/review/copy", json={"session_token": seed["session_token"]})
        assert cp.status_code == 200, cp.text
        b = cp.json()["data"]
        assert b["effective_text"]
        assert b["char_count"] == len(b["effective_text"])
        assert b["source"] in ("GENERATED", "EDITED")
        assert b["copy_count"] == 1
        assert "id" not in b and "generated_review_id" not in b  # no internal ids
        assert "submit" not in cp.json()["message"].lower()

        # idempotent replay
        cp2 = client.post(f"/api/v1/r/{t}/review/copy", json={"session_token": seed["session_token"]})
        assert cp2.json()["data"]["copy_count"] == 2

        rd = client.post(
            f"/api/v1/r/{t}/review/redirect", json={"session_token": seed["session_token"]}
        )
        assert rd.status_code == 200, rd.text
        rb = rd.json()["data"]
        assert rb["google_review_url"] == "https://g.page/skyra"
        assert rb["redirect_count"] == 1
        msg = rd.json()["message"].lower()
        assert not any(w in msg for w in ("submit", "post", "publish"))
        body_text = rd.text.lower()
        assert "submitted" not in body_text and "posted" not in body_text

        st = client.get(
            f"/api/v1/r/{t}/review/handoff", params={"session_token": seed["session_token"]}
        )
        assert st.status_code == 200
        s = st.json()["data"]
        assert s["copied"] is True and s["redirected"] is True
        assert s["copy_count"] == 2 and s["redirect_count"] == 1
        assert s["google_review_url_available"] is True


def test_handoff_state_before_any_action():
    seed = _seed()
    with TestClient(app) as client:
        st = client.get(
            f"/api/v1/r/{seed['public_token']}/review/handoff",
            params={"session_token": seed["session_token"]},
        )
        s = st.json()["data"]
        assert s["copied"] is False and s["redirected"] is False
        assert s["copy_count"] == 0 and s["redirect_count"] == 0


# ----------------------------------------------------------------------
# Guards
# ----------------------------------------------------------------------
def test_private_route_is_409_on_all_endpoints():
    seed = _seed(private=True)
    t = seed["public_token"]
    with TestClient(app) as client:
        assert client.post(f"/api/v1/r/{t}/review/copy", json={"session_token": seed["session_token"]}).status_code == 409
        assert client.post(f"/api/v1/r/{t}/review/redirect", json={"session_token": seed["session_token"]}).status_code == 409
        assert client.get(f"/api/v1/r/{t}/review/handoff", params={"session_token": seed["session_token"]}).status_code == 409


def test_no_generated_review_is_409():
    seed = _seed(generated=False)
    t = seed["public_token"]
    with TestClient(app) as client:
        assert client.post(f"/api/v1/r/{t}/review/copy", json={"session_token": seed["session_token"]}).status_code == 409
        assert client.post(f"/api/v1/r/{t}/review/redirect", json={"session_token": seed["session_token"]}).status_code == 409


def test_redirect_without_configured_url_is_409():
    seed = _seed(google_url=False)
    t = seed["public_token"]
    with TestClient(app) as client:
        r = client.post(f"/api/v1/r/{t}/review/redirect", json={"session_token": seed["session_token"]})
        assert r.status_code == 409, r.text
        # copy still works — it does not need a URL
        assert client.post(f"/api/v1/r/{t}/review/copy", json={"session_token": seed["session_token"]}).status_code == 200
        st = client.get(f"/api/v1/r/{t}/review/handoff", params={"session_token": seed["session_token"]})
        assert st.json()["data"]["google_review_url_available"] is False


def test_unknown_token_is_404():
    with TestClient(app) as client:
        assert client.post("/api/v1/r/nope/review/copy", json={"session_token": "x"}).status_code == 404


def test_extra_fields_rejected():
    seed = _seed()
    with TestClient(app) as client:
        bad = client.post(
            f"/api/v1/r/{seed['public_token']}/review/copy",
            json={"session_token": seed["session_token"], "rating": 1, "generated_review_id": str(uuid.uuid4())},
        )
        assert bad.status_code == 422


def test_no_jwt_required():
    seed = _seed()
    with TestClient(app) as client:
        assert client.post(
            f"/api/v1/r/{seed['public_token']}/review/copy",
            json={"session_token": seed["session_token"]},
        ).status_code == 200


# ----------------------------------------------------------------------
# Rate limiting
# ----------------------------------------------------------------------
def test_handoff_surface_is_ip_rate_limited():
    seed = _seed()
    strict = build_rate_limit_dependency(
        RedisClient(isolated_redis_url()),
        limit=2,
        window_seconds=60,
        scope=f"rl-h-{uuid.uuid4().hex}",
    )
    app.dependency_overrides[handoff_rate_limit] = strict
    try:
        with TestClient(app) as client:
            codes = [
                client.get(
                    f"/api/v1/r/{seed['public_token']}/review/handoff",
                    params={"session_token": seed["session_token"]},
                ).status_code
                for _ in range(3)
            ]
    finally:
        app.dependency_overrides.pop(handoff_rate_limit, None)
    assert codes[2] == 429
