"""End-to-end HTTP tests for the RC-3 public completion surface
(`POST /api/v1/r/{public_token}/feedback` and `/words`) against the real
app + real Postgres/Redis. Same seeding posture as RC-1/RC-2's public API
tests (own `asyncio.run` loop, dispose the shared engine before opening a
`TestClient`).
"""

import asyncio
import threading
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient

from app.api.deps import completion_rate_limit
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.enums import ReviewRoute
from app.repositories.review_session_repository import ReviewSessionRepository
from app.services.tokens import new_session_token
from sendlo_shared.redis import RedisClient, build_rate_limit_dependency
from sendlo_shared.utils import utcnow
from tests._rc2_helpers import seed_beauty_salon, seed_business_ready
from tests._rc3_helpers import drive_to_questionnaire_completed
from tests.redis_test_utils import isolated_redis_url


def _seed_private(*, rating: int = 2) -> dict:
    async def _impl() -> dict:
        async with database.session_scope() as session:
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
            await repo.apply_rating(
                rs,
                rating=rating,
                route=ReviewRoute.GOOGLE if rating >= 4 else ReviewRoute.PRIVATE,
                rated_at=utcnow(),
            )
            out = {"public_token": campaign.public_token, "session_token": rs.session_token}
        await database.dispose()
        return out

    return asyncio.run(_impl())


def _seed_questionnaire_completed() -> dict:
    async def _impl() -> dict:
        async with database.session_scope() as session:
            niche, services = await seed_beauty_salon(session)
            biz, loc, campaign = await seed_business_ready(
                session,
                niche_id=niche.id,
                enabled_service_ids=[services["haircut"].id, services["nails"].id],
            )
            rs = await drive_to_questionnaire_completed(
                session, campaign, service_ids=[services["haircut"].id]
            )
            out = {"public_token": campaign.public_token, "session_token": rs.session_token}
        await database.dispose()
        return out

    return asyncio.run(_impl())


# ----------------------------------------------------------------------
# /feedback
# ----------------------------------------------------------------------
def test_private_feedback_happy_path_and_idempotent_replay():
    seed = _seed_private(rating=2)
    token = seed["public_token"]
    with TestClient(app) as client:
        first = client.post(
            f"/api/v1/r/{token}/feedback",
            json={"session_token": seed["session_token"], "text": "Waited far too long."},
        )
        assert first.status_code == 200, first.text
        body = first.json()["data"]
        assert body["state"] == "PRIVATE_FEEDBACK_SUBMITTED"
        assert body["already_submitted"] is False
        assert "google_review_url" not in body  # never on this route

        again = client.post(
            f"/api/v1/r/{token}/feedback",
            json={"session_token": seed["session_token"], "text": "different text"},
        )
        assert again.status_code == 200, again.text
        assert again.json()["data"]["already_submitted"] is True


def test_private_feedback_wrong_route_is_409():
    seed = _seed_private(rating=5)  # GOOGLE
    with TestClient(app) as client:
        r = client.post(
            f"/api/v1/r/{seed['public_token']}/feedback",
            json={"session_token": seed["session_token"], "text": "hi"},
        )
        assert r.status_code == 409, r.text


def test_private_feedback_requires_no_jwt_and_forbids_extra_fields():
    seed = _seed_private(rating=1)
    with TestClient(app) as client:
        ok = client.post(
            f"/api/v1/r/{seed['public_token']}/feedback",
            json={"session_token": seed["session_token"], "text": "no auth needed"},
        )
        assert ok.status_code == 200, ok.text

    seed2 = _seed_private(rating=1)
    with TestClient(app) as client:
        bad = client.post(
            f"/api/v1/r/{seed2['public_token']}/feedback",
            json={
                "session_token": seed2["session_token"],
                "text": "x",
                "business_id": str(uuid.uuid4()),  # must be rejected, not trusted
            },
        )
        assert bad.status_code == 422, bad.text


def test_private_feedback_unknown_token_is_404():
    with TestClient(app) as client:
        r = client.post(
            "/api/v1/r/not-a-real-token/feedback",
            json={"session_token": "whatever", "text": "hi"},
        )
        assert r.status_code == 404, r.text


def test_private_feedback_empty_text_is_422():
    seed = _seed_private(rating=3)
    with TestClient(app) as client:
        r = client.post(
            f"/api/v1/r/{seed['public_token']}/feedback",
            json={"session_token": seed["session_token"], "text": "   "},
        )
        assert r.status_code == 422, r.text


# ----------------------------------------------------------------------
# /words
# ----------------------------------------------------------------------
def test_words_happy_path_and_idempotent_replay():
    seed = _seed_questionnaire_completed()
    token = seed["public_token"]
    with TestClient(app) as client:
        first = client.post(
            f"/api/v1/r/{token}/words",
            json={"session_token": seed["session_token"], "text": "Best haircut in years."},
        )
        assert first.status_code == 200, first.text
        body = first.json()["data"]
        assert body["state"] == "REVIEW_COLLECTED"
        assert body["already_collected"] is False
        assert body["google_review_url"] == "https://g.page/skyra"

        again = client.post(
            f"/api/v1/r/{token}/words",
            json={"session_token": seed["session_token"], "text": "rewritten words"},
        )
        assert again.status_code == 200, again.text
        assert again.json()["data"]["already_collected"] is True


def test_words_before_questionnaire_complete_is_409():
    seed = _seed_private(rating=5)  # GOOGLE, but questionnaire not completed
    with TestClient(app) as client:
        r = client.post(
            f"/api/v1/r/{seed['public_token']}/words",
            json={"session_token": seed["session_token"], "text": "too early"},
        )
        assert r.status_code == 409, r.text


def test_words_low_rating_is_409():
    seed = _seed_private(rating=2)
    with TestClient(app) as client:
        r = client.post(
            f"/api/v1/r/{seed['public_token']}/words",
            json={"session_token": seed["session_token"], "text": "not allowed"},
        )
        assert r.status_code == 409, r.text


def test_words_rejects_client_supplied_pinned_data_fields():
    seed = _seed_questionnaire_completed()
    with TestClient(app) as client:
        bad = client.post(
            f"/api/v1/r/{seed['public_token']}/words",
            json={
                "session_token": seed["session_token"],
                "text": "hi",
                "service_ids": [str(uuid.uuid4())],
                "question_set_version_ids": [str(uuid.uuid4())],
                "rating": 1,
            },
        )
        assert bad.status_code == 422, bad.text


def test_words_over_limit_is_422():
    seed = _seed_questionnaire_completed()
    with TestClient(app) as client:
        limit = get_settings().review_words_max_length
        r = client.post(
            f"/api/v1/r/{seed['public_token']}/words",
            json={"session_token": seed["session_token"], "text": "x" * (limit + 1)},
        )
        assert r.status_code == 422, r.text


# ----------------------------------------------------------------------
# RC-8: genuine concurrent HTTP submission
# ----------------------------------------------------------------------
def _concurrent_posts(client: TestClient, *, path: str, bodies: list[dict]):
    """Fire `len(bodies)` real, overlapping HTTP requests at `client` from
    separate OS threads (not a sequential replay) and return their
    responses in call order. `TestClient` dispatches submissions from any
    calling thread onto its one running app event loop, so these requests
    genuinely interleave there — the same DB-level race two real concurrent
    browsers hitting the same session would produce."""
    responses: list = [None] * len(bodies)
    barrier = threading.Barrier(len(bodies))

    def _call(i: int, body: dict) -> None:
        barrier.wait()
        responses[i] = client.post(path, json=body)

    threads = [
        threading.Thread(target=_call, args=(i, body)) for i, body in enumerate(bodies)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return responses


def test_concurrent_private_feedback_http_requests_never_500_and_are_idempotent():
    seed = _seed_private(rating=2)
    token = seed["public_token"]
    with TestClient(app) as client:
        r1, r2 = _concurrent_posts(
            client,
            path=f"/api/v1/r/{token}/feedback",
            bodies=[
                {"session_token": seed["session_token"], "text": "first concurrent try"},
                {"session_token": seed["session_token"], "text": "second concurrent try"},
            ],
        )

    assert r1.status_code == 200, r1.text
    assert r2.status_code == 200, r2.text
    flags = sorted([r1.json()["data"]["already_submitted"], r2.json()["data"]["already_submitted"]])
    assert flags == [False, True]
    assert r1.json()["data"]["state"] == "PRIVATE_FEEDBACK_SUBMITTED"
    assert r2.json()["data"]["state"] == "PRIVATE_FEEDBACK_SUBMITTED"


def test_concurrent_words_http_requests_never_500_and_are_idempotent():
    seed = _seed_questionnaire_completed()
    token = seed["public_token"]
    with TestClient(app) as client:
        r1, r2 = _concurrent_posts(
            client,
            path=f"/api/v1/r/{token}/words",
            bodies=[
                {"session_token": seed["session_token"], "text": "first concurrent words"},
                {"session_token": seed["session_token"], "text": "second concurrent words"},
            ],
        )

    assert r1.status_code == 200, r1.text
    assert r2.status_code == 200, r2.text
    flags = sorted([r1.json()["data"]["already_collected"], r2.json()["data"]["already_collected"]])
    assert flags == [False, True]
    assert r1.json()["data"]["state"] == "REVIEW_COLLECTED"
    assert r2.json()["data"]["state"] == "REVIEW_COLLECTED"


# ----------------------------------------------------------------------
# Rate limiting + AI-never-called
# ----------------------------------------------------------------------
def test_completion_surface_is_ip_rate_limited():
    seed = _seed_private(rating=2)
    strict = build_rate_limit_dependency(
        RedisClient(isolated_redis_url()),
        limit=2,
        window_seconds=60,
        scope=f"rl-c-{uuid.uuid4().hex}",
    )
    app.dependency_overrides[completion_rate_limit] = strict
    try:
        with TestClient(app) as client:
            codes = [
                client.post(
                    f"/api/v1/r/{seed['public_token']}/feedback",
                    json={"session_token": seed["session_token"], "text": f"try {i}"},
                ).status_code
                for i in range(3)
            ]
    finally:
        app.dependency_overrides.pop(completion_rate_limit, None)
    assert codes[2] == 429


def test_ai_generator_is_never_called_during_the_rc3_completion_flow(monkeypatch):
    """The full high-rating public flow through `/words` (and the
    low-rating flow through `/feedback`) must never touch a questionnaire
    generator — AI is configuration-time only."""
    from app.services.ai.providers.template_generator import TemplateQuestionnaireGenerator

    calls = {"n": 0}
    real = TemplateQuestionnaireGenerator.generate

    async def _counting(self, *args, **kwargs):
        calls["n"] += 1
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(TemplateQuestionnaireGenerator, "generate", _counting)

    high = _seed_questionnaire_completed()
    low = _seed_private(rating=2)
    with TestClient(app) as client:
        assert client.post(
            f"/api/v1/r/{high['public_token']}/words",
            json={"session_token": high["session_token"], "text": "great"},
        ).status_code == 200
        assert client.post(
            f"/api/v1/r/{low['public_token']}/feedback",
            json={"session_token": low["session_token"], "text": "not great"},
        ).status_code == 200

    assert calls["n"] == 0
