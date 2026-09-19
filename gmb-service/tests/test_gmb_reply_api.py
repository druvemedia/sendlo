"""End-to-end HTTP tests for AI-COMMON-3's `/gmb/reviews/{id}/reply*`
surface, against the real app + real Postgres/Redis. Mirrors
review-service's `test_review_generation_public_api.py` seeding posture:
seed via a real-commit `asyncio.run` block (`database.session_scope()`,
disposing the engine before opening a `TestClient`), then inject the fake
generator by monkeypatching `app.api.deps.get_reply_generator` (the same
shape review-service monkeypatches `get_review_generator`).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

_FAR_FUTURE = datetime(2099, 1, 1, tzinfo=timezone.utc)

import pytest
from fastapi.testclient import TestClient

import app.api.deps as deps
from app.api.v1.reply import reply_generate_rate_limit
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_review_repository import GmbReviewRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.ai.input import GMBReplyGenerationInput, GMBReplyGenerationResult
from app.services.location_service import LocationService
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.redis import RedisClient
from sendlo_shared.security import create_access_token
from tests.fake_google_client import FakeGoogleBusinessProfileClient


class _FixedTextGenerator:
    def __init__(self, text: str = "Thank you so much for your kind review!") -> None:
        self._text = text

    async def generate(self, inputs: GMBReplyGenerationInput) -> GMBReplyGenerationResult:  # noqa: ARG002
        return GMBReplyGenerationResult(
            text=self._text, provider="fake", model="fake-1", prompt_tokens=1, completion_tokens=1
        )


@pytest.fixture(autouse=True)
def _reply_api_env(monkeypatch):
    # AI-COMMON-5: get_reply_generator is now async (it may read Review
    # Service's remote provider chain) — the fake must be awaitable too.
    async def _fake_get_reply_generator(settings):  # noqa: ARG001
        return _FixedTextGenerator()

    monkeypatch.setattr(deps, "get_reply_generator", _fake_get_reply_generator)
    # Fresh Redis client per test — the module singleton's pool would be
    # reused across TestClient event loops and break (same reasoning as
    # review-service's own API test fixtures).
    monkeypatch.setattr(deps, "redis_client", RedisClient(get_settings().redis_url))
    app.dependency_overrides[reply_generate_rate_limit] = lambda: None
    yield
    app.dependency_overrides.pop(reply_generate_rate_limit, None)


def _auth_header(user_id: uuid.UUID) -> dict[str, str]:
    settings = get_settings()
    token = create_access_token(
        subject=str(user_id),
        secret_key=settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()),
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


def _seed_enabled_location_with_review(user_id: uuid.UUID) -> dict:
    async def _impl() -> dict:
        async with database.session_scope() as session:
            client = FakeGoogleBusinessProfileClient()
            settings = get_settings()
            oauth_service = GmbOAuthService(
                settings=settings,
                oauth_state_repo=OAuthStateRepository(session),
                gmb_account_repo=GmbAccountRepository(session),
                google_client=client,
            )
            url = await oauth_service.create_connect_request(user_id=user_id)
            state = url.split("state=")[1]
            account = await oauth_service.handle_callback(code="auth-code", state=state)

            location_service = LocationService(
                settings=settings,
                gmb_account_repo=GmbAccountRepository(session),
                gmb_location_repo=GmbLocationRepository(session),
                google_client=client,
                oauth_service=oauth_service,
            )
            locations = await location_service.discover_locations(user_id=user_id, account_id=account.id)
            location = await location_service.enable_location(user_id=user_id, location_id=locations[0].id)
            # This test file commits real rows (mirrors review-service's own
            # API-test seeding pattern) — unlike the rollback-scoped
            # db_session fixture, they persist across test files in the
            # same run. Push this location's review-sync schedule far into
            # the future so review_sync_worker's own "sync everything due"
            # tests (which scan ALL gmb_locations globally, not just their
            # own) never pick these up.
            location.next_review_sync_at = _FAR_FUTURE
            await session.flush()

            review_repo = GmbReviewRepository(session)
            now = datetime.now(timezone.utc)
            review, _, _ = await review_repo.upsert_from_google(
                gmb_location_id=location.id,
                google_review_id="rev-api-1",
                google_review_resource=f"{location.google_location_resource}/reviews/rev-api-1",
                reviewer_display_name="Jane D.",
                reviewer_profile_photo_url=None,
                reviewer_anonymous=False,
                star_rating=5,
                comment="Loved it!",
                google_create_time=now,
                google_update_time=now,
                google_reply_comment=None,
                google_reply_update_time=None,
                google_reply_state=None,
                google_policy_violation=None,
                google_review_reply_url=None,
                last_synced_at=now,
                content_retention_expires_at=now + timedelta(days=30),
            )
            out = {"review_id": str(review.id)}
        await database.dispose()
        return out

    return asyncio.run(_impl())


def test_generate_requires_authentication():
    with TestClient(app) as client:
        resp = client.post(f"/api/v1/gmb/reviews/{uuid.uuid4()}/reply")
    assert resp.status_code == 401


def test_get_reply_status_none_before_generation():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id)
    with TestClient(app) as client:
        resp = client.get(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id))
    assert resp.status_code == 200
    assert resp.json()["data"]["status"] == "none"


def test_generate_returns_ready_reply():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id)
    with TestClient(app) as client:
        resp = client.post(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id)
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["status"] == "ready"
    assert data["reply"]["reply_text"] == "Thank you so much for your kind review!"
    assert data["reply"]["provider"] == "fake"
    # never leaks internal diagnostics
    assert "input_hash" not in data["reply"]
    assert "input_snapshot" not in data["reply"]


def test_generate_is_idempotent_over_http():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id)
    with TestClient(app) as client:
        first = client.post(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id)
        )
        second = client.post(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id)
        )
    assert first.json()["data"]["reply"]["attempt"] == second.json()["data"]["reply"]["attempt"] == 1


def test_regenerate_creates_a_new_attempt_over_http():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id)
    with TestClient(app) as client:
        client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id))
        second = client.post(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/regenerate", headers=_auth_header(owner_id)
        )
    assert second.json()["data"]["reply"]["attempt"] == 2


def test_other_user_cannot_generate_for_someone_elses_review():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id)
    with TestClient(app) as client:
        resp = client.post(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(uuid.uuid4())
        )
    assert resp.status_code == 404
