"""End-to-end HTTP tests for GMB-5's `POST /gmb/reviews/{id}/reply/publish`,
against the real app + real Postgres/Redis. Mirrors `test_gmb_reply_api.py`'s
seeding/env posture, but ALSO monkeypatches `deps.google_client` (unlike
that file, which only needs the AI generator faked) — `publish()` is the
first reply-workflow method that calls `GoogleBusinessProfileClient`
directly via that shared dependency.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import app.api.deps as deps
from app.api.v1.reply import (
    reply_approve_rate_limit,
    reply_edit_rate_limit,
    reply_generate_rate_limit,
    reply_publish_rate_limit,
)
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
from tests.outbox_test_utils import delete_outbox_for_location

_FAR_FUTURE = datetime(2099, 1, 1, tzinfo=timezone.utc)
_APPROVED_TEXT = "Thank you so much for your kind review!"
# Locations seeded (and committed) by the current test: a confirmed reply writes a
# `gmb_event_outbox` row (Unified Notifications Phase 1) that has no foreign key to cascade from,
# so `_publish_api_env` deletes those rows after each test.
_SEEDED_LOCATION_IDS: list[uuid.UUID] = []


class _FixedTextGenerator:
    async def generate(self, inputs: GMBReplyGenerationInput) -> GMBReplyGenerationResult:  # noqa: ARG002
        return GMBReplyGenerationResult(
            text=_APPROVED_TEXT, provider="fake", model="fake-1", prompt_tokens=1, completion_tokens=1
        )


@pytest.fixture
def fake_client() -> FakeGoogleBusinessProfileClient:
    return FakeGoogleBusinessProfileClient()


@pytest.fixture(autouse=True)
def _publish_api_env(monkeypatch, fake_client):
    async def _fake_get_reply_generator(settings):  # noqa: ARG001
        return _FixedTextGenerator()

    monkeypatch.setattr(deps, "get_reply_generator", _fake_get_reply_generator)
    monkeypatch.setattr(deps, "google_client", fake_client)
    monkeypatch.setattr(deps, "redis_client", RedisClient(get_settings().redis_url))
    app.dependency_overrides[reply_generate_rate_limit] = lambda: None
    app.dependency_overrides[reply_edit_rate_limit] = lambda: None
    app.dependency_overrides[reply_approve_rate_limit] = lambda: None
    app.dependency_overrides[reply_publish_rate_limit] = lambda: None
    _SEEDED_LOCATION_IDS.clear()
    yield
    if _SEEDED_LOCATION_IDS:
        asyncio.run(_delete_outbox_rows(list(_SEEDED_LOCATION_IDS)))
        _SEEDED_LOCATION_IDS.clear()
    app.dependency_overrides.pop(reply_generate_rate_limit, None)
    app.dependency_overrides.pop(reply_edit_rate_limit, None)
    app.dependency_overrides.pop(reply_approve_rate_limit, None)
    app.dependency_overrides.pop(reply_publish_rate_limit, None)


async def _delete_outbox_rows(location_ids: list[uuid.UUID]) -> None:
    async with database.session_scope() as session:
        for location_id in location_ids:
            await delete_outbox_for_location(session, location_id)
    await database.dispose()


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


def _seed_enabled_location_with_review(user_id: uuid.UUID, client: FakeGoogleBusinessProfileClient) -> dict:
    async def _impl() -> dict:
        async with database.session_scope() as session:
            oauth_service = GmbOAuthService(
                settings=get_settings(),
                oauth_state_repo=OAuthStateRepository(session),
                gmb_account_repo=GmbAccountRepository(session),
                google_client=client,
            )
            url = await oauth_service.create_connect_request(user_id=user_id)
            state = url.split("state=")[1]
            account = await oauth_service.handle_callback(code="auth-code", state=state)

            location_service = LocationService(
                settings=get_settings(),
                gmb_account_repo=GmbAccountRepository(session),
                gmb_location_repo=GmbLocationRepository(session),
                google_client=client,
                oauth_service=oauth_service,
            )
            locations = await location_service.discover_locations(user_id=user_id, account_id=account.id)
            location = await location_service.enable_location(user_id=user_id, location_id=locations[0].id)
            location.next_review_sync_at = _FAR_FUTURE
            await session.flush()
            _SEEDED_LOCATION_IDS.append(location.id)

            review_repo = GmbReviewRepository(session)
            now = datetime.now(timezone.utc)
            review, _, _ = await review_repo.upsert_from_google(
                gmb_location_id=location.id,
                google_review_id="rev-publish-1",
                google_review_resource=f"{location.google_location_resource}/reviews/rev-publish-1",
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
            out = {"review_id": str(review.id), "google_review_resource": review.google_review_resource}
        await database.dispose()
        return out

    return asyncio.run(_impl())


def _approve_via_http(client: TestClient, review_id: str, owner_id: uuid.UUID) -> None:
    client.post(f"/api/v1/gmb/reviews/{review_id}/reply", headers=_auth_header(owner_id))
    client.post(f"/api/v1/gmb/reviews/{review_id}/reply/approve", headers=_auth_header(owner_id))


# ----------------------------------------------------------------------
# Authorization
# ----------------------------------------------------------------------
def test_publish_requires_authentication():
    with TestClient(app) as client:
        resp = client.post(f"/api/v1/gmb/reviews/{uuid.uuid4()}/reply/publish")
    assert resp.status_code == 401


def test_owner_can_publish_over_http(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id, fake_client)
    with TestClient(app) as client:
        _approve_via_http(client, seeded["review_id"], owner_id)
        resp = client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/publish", headers=_auth_header(owner_id))
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]["reply"]
    assert data["workflow_status"] == "PUBLISHED"
    assert data["published_at"] is not None


def test_non_owner_cannot_publish_over_http(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id, fake_client)
    with TestClient(app) as client:
        _approve_via_http(client, seeded["review_id"], owner_id)
        resp = client.post(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/publish", headers=_auth_header(uuid.uuid4())
        )
    assert resp.status_code == 404


def test_generated_only_reply_cannot_publish_over_http(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id, fake_client)
    with TestClient(app) as client:
        client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id))
        resp = client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/publish", headers=_auth_header(owner_id))
    assert resp.status_code == 409


def test_edited_only_reply_cannot_publish_over_http(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id, fake_client)
    with TestClient(app) as client:
        client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id))
        client.put(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply",
            json={"reply_text": "edited but not approved"},
            headers=_auth_header(owner_id),
        )
        resp = client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/publish", headers=_auth_header(owner_id))
    assert resp.status_code == 409


# ----------------------------------------------------------------------
# Request body / API contract
# ----------------------------------------------------------------------
def test_publish_ignores_and_does_not_require_a_request_body(fake_client):
    """GMB-5 Step 16: the endpoint takes NO body — posting an arbitrary
    `comment` must have no effect (it's simply not read by the route)."""
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id, fake_client)
    with TestClient(app) as client:
        _approve_via_http(client, seeded["review_id"], owner_id)
        resp = client.post(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/publish",
            json={"comment": "an injected, unapproved comment"},
            headers=_auth_header(owner_id),
        )
    assert resp.status_code == 200, resp.text
    assert (
        seeded["google_review_resource"],
        _APPROVED_TEXT,
    ) == fake_client.update_review_reply_call_log[-1]


def test_publish_is_rate_limited():
    app.dependency_overrides.pop(reply_publish_rate_limit, None)
    owner_id = uuid.uuid4()
    client_fake = FakeGoogleBusinessProfileClient()
    import app.api.deps as _deps

    _deps.google_client = client_fake
    seeded = _seed_enabled_location_with_review(owner_id, client_fake)
    try:
        with TestClient(app) as client:
            _approve_via_http(client, seeded["review_id"], owner_id)
            responses = [
                client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/publish", headers=_auth_header(owner_id))
                for _ in range(11)
            ]
        assert responses[-1].status_code == 429
        assert all(r.status_code == 200 for r in responses[:10])
    finally:
        app.dependency_overrides[reply_publish_rate_limit] = lambda: None


# ----------------------------------------------------------------------
# Response safety
# ----------------------------------------------------------------------
def test_publish_response_never_carries_tokens_or_raw_google_data(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id, fake_client)
    with TestClient(app) as client:
        _approve_via_http(client, seeded["review_id"], owner_id)
        resp = client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/publish", headers=_auth_header(owner_id))
    body = resp.text
    assert "access_token" not in body
    assert "refresh_token" not in body
    assert "fake-access-token" not in body
    data = resp.json()["data"]["reply"]
    assert "input_hash" not in data
    assert "input_snapshot" not in data


# ----------------------------------------------------------------------
# GMB-9C: published_text exposure + owner-replace over HTTP.
# ----------------------------------------------------------------------
def test_publish_response_exposes_published_text(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id, fake_client)
    with TestClient(app) as client:
        _approve_via_http(client, seeded["review_id"], owner_id)
        resp = client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/publish", headers=_auth_header(owner_id))
    data = resp.json()["data"]["reply"]
    assert data["published_text"] == _APPROVED_TEXT
    assert data["origin"] == "OWNER"
    assert data["approved_by"] == "OWNER"


def test_owner_can_replace_a_previously_published_reply_over_http(fake_client):
    """`fake_client` does not remember what `update_review_reply` was
    called with, so the pre-publish read Google would show is queued
    explicitly for the second publish — see
    `test_gmb_reply_provenance.py::_google_shows`."""
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id, fake_client)
    resource = seeded["google_review_resource"]
    with TestClient(app) as client:
        _approve_via_http(client, seeded["review_id"], owner_id)
        first = client.post(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/publish", headers=_auth_header(owner_id)
        )
        assert first.json()["data"]["reply"]["workflow_status"] == "PUBLISHED"

        client.put(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply",
            json={"reply_text": "Thank you again for visiting our salon!"},
            headers=_auth_header(owner_id),
        )
        client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/approve", headers=_auth_header(owner_id))
        fake_client.get_review_queue[resource] = [{"name": resource, "reviewReply": {"comment": _APPROVED_TEXT}}]
        second = client.post(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/publish", headers=_auth_header(owner_id)
        )
    assert second.status_code == 200, second.text  # never a 409 CONFLICT
    data = second.json()["data"]["reply"]
    assert data["workflow_status"] == "PUBLISHED"
    assert data["published_text"] == "Thank you again for visiting our salon!"
    assert fake_client.update_review_reply_calls == 2


async def _pull_and_park_next_review_sync(review_id: str) -> datetime:
    from app.models.gmb_location import GmbLocation
    from app.models.gmb_review import GmbReview

    async with database.session_scope() as session:
        review = await session.get(GmbReview, uuid.UUID(review_id))
        location = await session.get(GmbLocation, review.gmb_location_id)
        requested_for = location.next_review_sync_at
        location.next_review_sync_at = _FAR_FUTURE
    await database.dispose()
    return requested_for


# ----------------------------------------------------------------------
# Review-resource 404 (`reviews.get` / `reviews.updateReply`): same 502 status and
# envelope as any failed publish, distinguished by `errors[0].code` and `hold_reason`.
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("queue_name", "error_cls_name", "hold_reason", "writes"),
    [
        ("get_review_queue", "GoogleReviewReadNotFoundError", "GOOGLE_REVIEW_READ_NOT_FOUND", 0),
        ("update_review_reply_queue", "GoogleReviewReplyNotFoundError", "GOOGLE_REVIEW_REPLY_NOT_FOUND", 2),
    ],
)
def test_publish_review_404_is_a_controlled_502_with_a_distinct_code_and_no_regeneration(
    fake_client, queue_name, error_cls_name, hold_reason, writes
):
    import app.services.google_client as google_client_module

    error = getattr(google_client_module, error_cls_name)("not found")
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id, fake_client)
    # a write 404 gets one immediate retry, so both writes must 404 to reach the hold
    getattr(fake_client, queue_name)[seeded["google_review_resource"]] = [error] * (
        2 if queue_name == "update_review_reply_queue" else 1
    )
    with TestClient(app) as client:
        _approve_via_http(client, seeded["review_id"], owner_id)
        resp = client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/publish", headers=_auth_header(owner_id))
        status_resp = client.get(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id))

    assert resp.status_code == 502  # unchanged status class for a failed publish
    body = resp.json()
    assert set(body) >= {"success", "message", "data", "errors", "metadata"}  # unchanged envelope
    assert body["success"] is False
    assert body["errors"][0]["code"] == "GOOGLE_REVIEW_NOT_FOUND"
    assert "http" not in resp.text and "accounts/" not in resp.text and "access_token" not in resp.text
    reply = status_resp.json()["data"]["reply"]
    assert reply["workflow_status"] == "PUBLISH_FAILED"  # existing owner-facing state, unchanged
    assert reply["hold_reason"] == hold_reason
    assert reply["approved_text"] == _APPROVED_TEXT  # approved text preserved
    assert reply["attempt"] == 1  # no regeneration / no second attempt
    assert fake_client.update_review_reply_calls == writes

    # A review 404 asks the existing sync worker for an early resync (the review was never
    # confirmed in a sync). This test COMMITS its rows, so park the location again afterwards —
    # otherwise it would be "due" for whichever later test runs the sync worker.
    assert asyncio.run(_pull_and_park_next_review_sync(seeded["review_id"])) <= datetime.now(timezone.utc)
