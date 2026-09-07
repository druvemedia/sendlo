"""End-to-end HTTP tests for the RC-4 public review-generation surface
(`/api/v1/r/{public_token}/review*`) against the real app + real
Postgres/Redis. Same seeding posture as RC-1/2/3 public API tests (own
`asyncio.run` loop, dispose the shared engine before opening a
`TestClient`). The `ReviewGenerator` is injected by monkeypatching
`app.api.deps.get_review_generator`.
"""

import asyncio
import uuid

import pytest
from fastapi.testclient import TestClient

import app.api.deps as deps
from app.api.deps import generation_rate_limit
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.services.ai.factory import _UnconfiguredReviewGenerator
from app.services.ai.providers.template_review_generator import TemplateReviewGenerator
from sendlo_shared.redis import RedisClient, build_rate_limit_dependency
from tests._rc2_helpers import seed_beauty_salon, seed_business_ready
from tests._rc4_helpers import RaisingGenerator, RecordingGenerator, drive_to_review_collected
from tests.redis_test_utils import isolated_redis_url


def _async_generator_factory(generator):
    """`deps.get_review_generator` is an async `(db, settings)` function
    (AI-1). Tests inject a fake by replacing it with an async wrapper of
    the same shape that ignores its args and yields the fake."""

    async def _factory(*_args, **_kwargs):
        return generator

    return _factory


@pytest.fixture(autouse=True)
def _rc4_api_env(monkeypatch):
    """Default a real deterministic structural generator, and disable the
    per-IP generation limiter (its cumulative counter across a whole test
    file would otherwise 429 later tests). The dedicated rate-limit test
    installs its own strict override."""
    monkeypatch.setattr(deps, "get_review_generator", _async_generator_factory(TemplateReviewGenerator()))
    # Fresh Redis client per test — the module singleton's pool would be
    # reused across TestClient event loops and break.
    monkeypatch.setattr(deps, "redis_client", RedisClient(get_settings().redis_url))
    app.dependency_overrides[generation_rate_limit] = lambda: None
    yield
    app.dependency_overrides.pop(generation_rate_limit, None)


def _use(monkeypatch, generator):
    monkeypatch.setattr(deps, "get_review_generator", _async_generator_factory(generator))


def _seed_review_collected(*, rating: int = 5) -> dict:
    async def _impl() -> dict:
        async with database.session_scope() as session:
            niche, services = await seed_beauty_salon(session)
            biz, loc, campaign = await seed_business_ready(
                session,
                niche_id=niche.id,
                enabled_service_ids=[services["haircut"].id, services["nails"].id],
            )
            rs = await drive_to_review_collected(
                session, campaign, service_ids=[services["haircut"].id], rating=rating
            )
            out = {"public_token": campaign.public_token, "session_token": rs.session_token}
        await database.dispose()
        return out

    return asyncio.run(_impl())


def _seed_private() -> dict:
    async def _impl() -> dict:
        async with database.session_scope() as session:
            from datetime import timedelta

            from app.models.enums import ReviewRoute
            from app.repositories.review_session_repository import ReviewSessionRepository
            from app.services.tokens import new_session_token
            from sendlo_shared.utils import utcnow

            niche, services = await seed_beauty_salon(session)
            biz, loc, campaign = await seed_business_ready(
                session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id]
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
            await repo.apply_rating(rs, rating=2, route=ReviewRoute.PRIVATE, rated_at=utcnow())
            out = {"public_token": campaign.public_token, "session_token": rs.session_token}
        await database.dispose()
        return out

    return asyncio.run(_impl())


# ----------------------------------------------------------------------
# Happy path
# ----------------------------------------------------------------------
def test_generate_then_get_then_edit(monkeypatch):
    _use(monkeypatch, RecordingGenerator())
    seed = _seed_review_collected()
    t = seed["public_token"]
    with TestClient(app) as client:
        gen = client.post(f"/api/v1/r/{t}/review", json={"session_token": seed["session_token"]})
        assert gen.status_code == 200, gen.text
        body = gen.json()["data"]
        assert body["status"] == "ready"
        assert body["already_generated"] is False
        assert body["attempt"] == 1
        assert body["review"]["generated_text"]
        assert body["review"]["effective_text"] == body["review"]["generated_text"]
        assert body["review"]["edited_text"] is None

        # idempotent
        again = client.post(f"/api/v1/r/{t}/review", json={"session_token": seed["session_token"]})
        assert again.json()["data"]["already_generated"] is True

        got = client.get(f"/api/v1/r/{t}/review", params={"session_token": seed["session_token"]})
        assert got.status_code == 200
        assert got.json()["data"]["status"] == "ready"

        edited = client.put(
            f"/api/v1/r/{t}/review/text",
            json={"session_token": seed["session_token"], "text": "  My tightened wording.  "},
        )
        assert edited.status_code == 200, edited.text
        e = edited.json()["data"]["review"]
        assert e["edited_text"] == "My tightened wording."
        assert e["effective_text"] == "My tightened wording."
        assert e["generated_text"] == body["review"]["generated_text"]  # untouched


def test_regenerate_creates_new_attempt(monkeypatch):
    _use(monkeypatch, RecordingGenerator())
    seed = _seed_review_collected()
    t = seed["public_token"]
    with TestClient(app) as client:
        client.post(f"/api/v1/r/{t}/review", json={"session_token": seed["session_token"]})
        r = client.post(
            f"/api/v1/r/{t}/review/regenerate", json={"session_token": seed["session_token"]}
        )
        assert r.status_code == 200, r.text
        assert r.json()["data"]["attempt"] == 2


# ----------------------------------------------------------------------
# Route / state guards
# ----------------------------------------------------------------------
def test_private_route_is_409_everywhere_and_never_calls_ai(monkeypatch):
    gen = RecordingGenerator()
    _use(monkeypatch, gen)
    seed = _seed_private()
    t = seed["public_token"]
    with TestClient(app) as client:
        assert client.post(f"/api/v1/r/{t}/review", json={"session_token": seed["session_token"]}).status_code == 409
        assert client.post(f"/api/v1/r/{t}/review/regenerate", json={"session_token": seed["session_token"]}).status_code == 409
        assert client.put(f"/api/v1/r/{t}/review/text", json={"session_token": seed["session_token"], "text": "x"}).status_code == 409
        assert client.get(f"/api/v1/r/{t}/review", params={"session_token": seed["session_token"]}).status_code == 409
    assert gen.calls == 0


def test_unknown_token_is_404(monkeypatch):
    with TestClient(app) as client:
        r = client.post("/api/v1/r/not-real/review", json={"session_token": "whatever"})
        assert r.status_code == 404


def test_extra_fields_are_rejected(monkeypatch):
    _use(monkeypatch, RecordingGenerator())
    seed = _seed_review_collected()
    with TestClient(app) as client:
        bad = client.post(
            f"/api/v1/r/{seed['public_token']}/review",
            json={
                "session_token": seed["session_token"],
                "rating": 1,
                "service_ids": [str(uuid.uuid4())],
                "business_id": str(uuid.uuid4()),
            },
        )
        assert bad.status_code == 422, bad.text


def test_edit_too_long_is_422(monkeypatch):
    _use(monkeypatch, RecordingGenerator())
    seed = _seed_review_collected()
    t = seed["public_token"]
    with TestClient(app) as client:
        client.post(f"/api/v1/r/{t}/review", json={"session_token": seed["session_token"]})
        r = client.put(
            f"/api/v1/r/{t}/review/text",
            json={"session_token": seed["session_token"], "text": "x" * 20001},
        )
        assert r.status_code == 422


# ----------------------------------------------------------------------
# Failure isolation
# ----------------------------------------------------------------------
def test_provider_unconfigured_is_502_and_persists_nothing(monkeypatch):
    _use(monkeypatch, _UnconfiguredReviewGenerator("none"))
    seed = _seed_review_collected()
    t = seed["public_token"]
    with TestClient(app) as client:
        r = client.post(f"/api/v1/r/{t}/review", json={"session_token": seed["session_token"]})
        assert r.status_code == 502, r.text
        got = client.get(f"/api/v1/r/{t}/review", params={"session_token": seed["session_token"]})
        assert got.json()["data"]["status"] == "none"  # no attempt row at all


def test_provider_error_is_502_but_records_failure_and_keeps_review_collected(monkeypatch):
    _use(monkeypatch, RaisingGenerator(RuntimeError("boom")))
    seed = _seed_review_collected()
    t = seed["public_token"]
    with TestClient(app) as client:
        r = client.post(f"/api/v1/r/{t}/review", json={"session_token": seed["session_token"]})
        assert r.status_code == 502, r.text
        # the FAILED attempt row was committed despite the 502
        got = client.get(f"/api/v1/r/{t}/review", params={"session_token": seed["session_token"]})
        assert got.json()["data"]["status"] == "failed"
        # a subsequent real generation still works (REVIEW_COLLECTED intact)
        monkeypatch.setattr(
            deps, "get_review_generator", _async_generator_factory(RecordingGenerator())
        )
        ok = client.post(
            f"/api/v1/r/{t}/review/regenerate", json={"session_token": seed["session_token"]}
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["data"]["attempt"] == 2


# ----------------------------------------------------------------------
# Rate limiting
# ----------------------------------------------------------------------
def test_generation_surface_is_ip_rate_limited(monkeypatch):
    _use(monkeypatch, RecordingGenerator())
    seed = _seed_review_collected()
    strict = build_rate_limit_dependency(
        RedisClient(isolated_redis_url()),
        limit=2,
        window_seconds=60,
        scope=f"rl-gen-{uuid.uuid4().hex}",
    )
    app.dependency_overrides[generation_rate_limit] = strict
    try:
        with TestClient(app) as client:
            codes = [
                client.get(
                    f"/api/v1/r/{seed['public_token']}/review",
                    params={"session_token": seed["session_token"]},
                ).status_code
                for _ in range(3)
            ]
    finally:
        app.dependency_overrides.pop(generation_rate_limit, None)
    assert codes[2] == 429


def test_no_jwt_required(monkeypatch):
    _use(monkeypatch, RecordingGenerator())
    seed = _seed_review_collected()
    with TestClient(app) as client:
        r = client.post(
            f"/api/v1/r/{seed['public_token']}/review",
            json={"session_token": seed["session_token"]},
        )
        assert r.status_code == 200, r.text
