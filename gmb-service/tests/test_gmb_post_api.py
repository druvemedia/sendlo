"""End-to-end HTTP tests for AI-COMMON-4's `/gmb/locations/{id}/posts*`
surface, against the real app + real Postgres/Redis. Mirrors
`test_gmb_reply_api.py`'s (AI-COMMON-3) seeding posture: seed via a
real-commit `asyncio.run` block (`database.session_scope()`, disposing the
engine before opening a `TestClient`), then inject the fake generator by
monkeypatching `app.api.deps.get_post_generator`.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import app.api.deps as deps
from app.api.v1.posts import post_generate_rate_limit
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.ai.post_input import GMBPostGenerationInput, GMBPostGenerationResult
from app.services.location_service import LocationService
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.redis import RedisClient
from sendlo_shared.security import create_access_token
from tests.fake_google_client import FakeGoogleBusinessProfileClient

_FAR_FUTURE = datetime(2099, 1, 1, tzinfo=timezone.utc)


class _FixedTextGenerator:
    def __init__(self, body: str = "We just launched our new winter treatments!") -> None:
        self._body = body

    async def generate(self, inputs: GMBPostGenerationInput) -> GMBPostGenerationResult:
        return GMBPostGenerationResult(
            title=inputs.topic, body=self._body, cta_text=inputs.cta_text,
            provider="fake", model="fake-1", prompt_tokens=1, completion_tokens=1,
        )


@pytest.fixture(autouse=True)
def _post_api_env(monkeypatch):
    # AI-COMMON-5: get_post_generator is now async (it may read Review
    # Service's remote provider chain) — the fake must be awaitable too.
    async def _fake_get_post_generator(settings):  # noqa: ARG001
        return _FixedTextGenerator()

    monkeypatch.setattr(deps, "get_post_generator", _fake_get_post_generator)
    monkeypatch.setattr(deps, "redis_client", RedisClient(get_settings().redis_url))
    app.dependency_overrides[post_generate_rate_limit] = lambda: None
    yield
    app.dependency_overrides.pop(post_generate_rate_limit, None)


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


def _seed_enabled_location(user_id: uuid.UUID) -> dict:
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
            # Same review-sync-worker isolation fix as test_gmb_reply_api.py.
            location.next_review_sync_at = _FAR_FUTURE
            await session.flush()

            out = {"location_id": str(location.id)}
        await database.dispose()
        return out

    return asyncio.run(_impl())


def test_generate_requires_authentication():
    with TestClient(app) as client:
        resp = client.post(f"/api/v1/gmb/locations/{uuid.uuid4()}/posts/generate", json={"post_type": "UPDATE"})
    assert resp.status_code == 401


def test_generate_returns_generated_post():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id)
    with TestClient(app) as client:
        resp = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate",
            json={"post_type": "UPDATE", "topic": "New winter menu"},
            headers=_auth_header(owner_id),
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["post_type"] == "UPDATE"
    assert data["body"] == "We just launched our new winter treatments!"
    assert data["provider"] == "fake"
    assert "input_hash" not in data
    assert "input_snapshot" not in data


def test_unsupported_post_type_is_422():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id)
    with TestClient(app) as client:
        resp = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate",
            json={"post_type": "PROMOTION"},
            headers=_auth_header(owner_id),
        )
    assert resp.status_code == 422


def test_offer_without_offer_details_is_rejected():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id)
    with TestClient(app) as client:
        resp = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate",
            json={"post_type": "OFFER"},
            headers=_auth_header(owner_id),
        )
    assert resp.status_code == 422


def test_list_and_get_posts():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id)
    with TestClient(app) as client:
        generated = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate",
            json={"post_type": "UPDATE", "topic": "x"},
            headers=_auth_header(owner_id),
        ).json()["data"]

        listed = client.get(
            f"/api/v1/gmb/locations/{seeded['location_id']}/posts", headers=_auth_header(owner_id)
        )
        assert listed.status_code == 200
        assert listed.json()["metadata"]["total"] == 1

        fetched = client.get(f"/api/v1/gmb/posts/{generated['id']}", headers=_auth_header(owner_id))
        assert fetched.status_code == 200
        assert fetched.json()["data"]["id"] == generated["id"]


def test_other_user_cannot_access_someone_elses_post():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id)
    with TestClient(app) as client:
        generated = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate",
            json={"post_type": "UPDATE"},
            headers=_auth_header(owner_id),
        ).json()["data"]

        resp = client.get(f"/api/v1/gmb/posts/{generated['id']}", headers=_auth_header(uuid.uuid4()))
    assert resp.status_code == 404


def test_extra_fields_are_rejected():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id)
    with TestClient(app) as client:
        resp = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate",
            json={"post_type": "UPDATE", "unexpected_field": "x"},
            headers=_auth_header(owner_id),
        )
    assert resp.status_code == 422
