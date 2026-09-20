"""HTTP tests for `GET/PUT /gmb/locations/{id}/context` against the real app + real Postgres (GMB-HARDEN-BE-1).

D-1: `language: null` resets to the persisted default instead of a 500.
D-2: over-long values are an ordinary 422 (FastAPI validation envelope) BEFORE the repository/database.
Seeding posture mirrors `test_locations_api.py`.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

import app.api.deps as deps
import app.api.v1.locations as locations_router
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.gmb_location import GmbLocation
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.redis import RedisClient
from sendlo_shared.security import create_access_token
from tests.fake_google_client import FakeGoogleBusinessProfileClient

_FAR_FUTURE = datetime(2099, 1, 1, tzinfo=timezone.utc)


def _neutralize_review_sync_for_account(account_id: str) -> None:
    """This file real-commits `GmbLocation` rows (see `test_locations_api.py`) — park their sync schedule so
    `test_review_sync_worker.py`'s global "sync every due location" test never picks them up."""

    async def _impl() -> None:
        async with database.session_scope() as session:
            await session.execute(
                update(GmbLocation)
                .where(GmbLocation.gmb_account_id == uuid.UUID(account_id))
                .values(next_review_sync_at=_FAR_FUTURE)
            )
            await session.commit()
        await database.dispose()

    asyncio.run(_impl())


@pytest.fixture(autouse=True)
def _context_api_env(monkeypatch):
    fresh_redis = RedisClient(get_settings().redis_url)
    monkeypatch.setattr(deps, "redis_client", fresh_redis)
    monkeypatch.setattr(locations_router, "redis_client", fresh_redis)
    app.dependency_overrides[locations_router.discover_locations_rate_limit] = lambda: None
    yield
    app.dependency_overrides.pop(locations_router.discover_locations_rate_limit, None)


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


def _seed_location(monkeypatch) -> tuple[uuid.UUID, str]:
    """A user with one discovered location. Returns (user_id, location_id)."""
    google = FakeGoogleBusinessProfileClient()
    monkeypatch.setattr(deps, "google_client", google)
    user_id = uuid.uuid4()

    async def _connect() -> str:
        async with database.session_scope() as session:
            oauth = GmbOAuthService(
                settings=get_settings(),
                oauth_state_repo=OAuthStateRepository(session),
                gmb_account_repo=GmbAccountRepository(session),
                google_client=google,
            )
            url = await oauth.create_connect_request(user_id=user_id)
            account = await oauth.handle_callback(code="auth-code", state=url.split("state=")[1])
            account_id = str(account.id)
        await database.dispose()
        return account_id

    account_id = asyncio.run(_connect())
    with TestClient(app) as client:
        resp = client.get(f"/api/v1/gmb/accounts/{account_id}/locations", headers=_auth_header(user_id))
    assert resp.status_code == 200, resp.text
    _neutralize_review_sync_for_account(account_id)
    return user_id, resp.json()["data"][0]["id"]


def _put(user_id, location_id, body):
    with TestClient(app) as client:
        return client.put(f"/api/v1/gmb/locations/{location_id}/context", json=body, headers=_auth_header(user_id))


def _get(user_id, location_id):
    with TestClient(app) as client:
        return client.get(f"/api/v1/gmb/locations/{location_id}/context", headers=_auth_header(user_id))


# ----------------------------------------------------------------------------------------- D-1
def test_existing_language_hi_then_null_becomes_en_with_a_200(monkeypatch):
    user_id, location_id = _seed_location(monkeypatch)

    saved = _put(user_id, location_id, {"language": "hi", "business_name": "Acme"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"]["language"] == "hi"

    cleared = _put(user_id, location_id, {"language": None})

    assert cleared.status_code == 200, cleared.text  # previously: 500 "An unexpected error occurred"
    body = cleared.json()
    assert body["success"] is True
    assert body["data"]["language"] == "en"  # the response language is a non-null string
    assert body["data"]["business_name"] == "Acme"  # only language changed
    assert _get(user_id, location_id).json()["data"]["language"] == "en"  # and it is what was persisted


def test_first_creation_with_language_null_is_valid(monkeypatch):
    user_id, location_id = _seed_location(monkeypatch)
    assert _get(user_id, location_id).json()["data"] is None  # nothing saved yet

    resp = _put(user_id, location_id, {"language": None})

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["language"] == "en"


def test_updating_an_existing_context_returns_200_with_a_fresh_updated_at(monkeypatch):
    """Any UPDATE of an existing row used to be a 500 (`MissingGreenlet`: the DB-side `updated_at` was left expired
    and the response serialiser lazy-loaded it). Independent of `language` — this is the plain update path."""
    user_id, location_id = _seed_location(monkeypatch)
    first = _put(user_id, location_id, {"business_name": "Acme"})
    assert first.status_code == 200, first.text

    second = _put(user_id, location_id, {"business_name": "Acme Co"})

    assert second.status_code == 200, second.text
    data = second.json()["data"]
    assert data["business_name"] == "Acme Co"
    assert data["updated_at"]  # populated, not a lazy-load failure
    assert data["updated_at"] >= first.json()["data"]["updated_at"]  # ISO-8601 strings compare chronologically


def test_omitting_language_keeps_it(monkeypatch):
    user_id, location_id = _seed_location(monkeypatch)
    _put(user_id, location_id, {"language": "hi"})

    resp = _put(user_id, location_id, {"category": "Cafe"})

    assert resp.status_code == 200
    assert resp.json()["data"]["language"] == "hi"


def test_other_nullable_fields_still_clear_normally(monkeypatch):
    user_id, location_id = _seed_location(monkeypatch)
    _put(
        user_id,
        location_id,
        {"business_name": "Acme", "category": "Cafe", "forbidden_topics": ["a"], "sign_off": "s", "language": "hi"},
    )

    resp = _put(
        user_id,
        location_id,
        {"business_name": None, "category": None, "forbidden_topics": None, "sign_off": None, "language": None},
    )

    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["business_name"] is None
    assert data["category"] is None
    assert data["forbidden_topics"] is None
    assert data["sign_off"] is None
    assert data["language"] == "en"


def test_a_language_null_request_never_surfaces_a_raw_database_error(monkeypatch):
    user_id, location_id = _seed_location(monkeypatch)
    _put(user_id, location_id, {"language": "hi"})

    resp = _put(user_id, location_id, {"language": None})

    raw = resp.text.lower()
    assert resp.status_code == 200
    assert "integrity" not in raw and "not-null" not in raw and "violates" not in raw and "unexpected error" not in raw


# ----------------------------------------------------------------------------------------- D-2
@pytest.mark.parametrize("field", ["business_name", "category", "brand_tone", "sign_off", "escalation_contact"])
def test_255_characters_accepted_and_256_is_a_422(monkeypatch, field):
    user_id, location_id = _seed_location(monkeypatch)

    ok = _put(user_id, location_id, {field: "x" * 255})
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"][field] == "x" * 255

    too_long = _put(user_id, location_id, {field: "x" * 256})
    assert too_long.status_code == 422
    body = too_long.json()
    assert body["success"] is False
    assert body["message"] == "Validation failed"  # the existing FastAPI validation envelope
    assert body["errors"] == [
        {"field": f"body.{field}", "message": "String should have at most 255 characters", "type": "string_too_long"}
    ]
    assert _get(user_id, location_id).json()["data"][field] == "x" * 255  # the rejected value did not overwrite


def test_language_16_accepted_17_is_a_422(monkeypatch):
    user_id, location_id = _seed_location(monkeypatch)

    ok = _put(user_id, location_id, {"language": "x" * 16})
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"]["language"] == "x" * 16

    too_long = _put(user_id, location_id, {"language": "x" * 17})
    assert too_long.status_code == 422
    assert too_long.json()["errors"] == [
        {"field": "body.language", "message": "String should have at most 16 characters", "type": "string_too_long"}
    ]
    assert _get(user_id, location_id).json()["data"]["language"] == "x" * 16


@pytest.mark.parametrize("field", ["forbidden_topics", "preferred_phrases"])
def test_each_list_element_is_validated_individually(monkeypatch, field):
    user_id, location_id = _seed_location(monkeypatch)

    ok = _put(user_id, location_id, {field: ["a", "x" * 255]})
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"][field] == ["a", "x" * 255]

    bad = _put(user_id, location_id, {field: ["a", "b", "x" * 256, "y" * 300]})
    assert bad.status_code == 422
    errors = bad.json()["errors"]
    assert [(e["field"], e["type"]) for e in errors] == [
        (f"body.{field}.2", "string_too_long"),
        (f"body.{field}.3", "string_too_long"),
    ]  # the offending elements, by index
    assert _get(user_id, location_id).json()["data"][field] == ["a", "x" * 255]


def test_null_and_omitted_values_keep_their_semantics_around_the_limits(monkeypatch):
    user_id, location_id = _seed_location(monkeypatch)
    _put(user_id, location_id, {"business_name": "Acme", "sign_off": "bye"})

    resp = _put(user_id, location_id, {"business_name": None})  # null clears; omitted sign_off stays

    assert resp.status_code == 200
    assert resp.json()["data"]["business_name"] is None
    assert resp.json()["data"]["sign_off"] == "bye"


def test_oversized_input_never_reaches_the_repository(monkeypatch):
    user_id, location_id = _seed_location(monkeypatch)
    calls: list[dict] = []

    async def _spy(self, **kwargs):  # pragma: no cover - must not run
        calls.append(kwargs)
        raise AssertionError("an oversized request reached the repository")

    monkeypatch.setattr(BusinessContextRepository, "upsert", _spy)

    for body in (
        {"business_name": "x" * 256},
        {"language": "x" * 17},
        {"forbidden_topics": ["ok", "x" * 256]},
        {"preferred_phrases": ["x" * 256]},
        {"sign_off": "x" * 256, "language": "x" * 17},
    ):
        resp = _put(user_id, location_id, body)
        assert resp.status_code == 422, (body, resp.text)

    assert calls == []


def test_a_within_limits_request_still_reaches_the_repository(monkeypatch):
    """The spy above is only meaningful if a VALID request does get through it."""
    user_id, location_id = _seed_location(monkeypatch)
    seen: list[dict] = []
    real_upsert = BusinessContextRepository.upsert

    async def _spy(self, **kwargs):
        seen.append(kwargs)
        return await real_upsert(self, **kwargs)

    monkeypatch.setattr(BusinessContextRepository, "upsert", _spy)

    assert _put(user_id, location_id, {"business_name": "x" * 255}).status_code == 200
    assert len(seen) == 1


def test_existing_request_rules_are_unchanged(monkeypatch):
    user_id, location_id = _seed_location(monkeypatch)

    extra = _put(user_id, location_id, {"unknown_key": "x"})
    assert extra.status_code == 422
    assert extra.json()["errors"][0]["type"] == "extra_forbidden"

    null_element = _put(user_id, location_id, {"forbidden_topics": ["ok", None]})
    assert null_element.status_code == 422

    # `Text` columns are still unlimited.
    long_text = _put(user_id, location_id, {"description": "x" * 5000, "brand_instructions": "y" * 5000})
    assert long_text.status_code == 200, long_text.text


def test_other_users_location_is_still_a_404(monkeypatch):
    user_id, location_id = _seed_location(monkeypatch)
    resp = _put(uuid.uuid4(), location_id, {"language": None})
    assert resp.status_code == 404
