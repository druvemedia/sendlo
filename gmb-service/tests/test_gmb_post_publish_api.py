"""End-to-end HTTP tests for GMB-6's `PUT /gmb/posts/{id}`,
`POST /gmb/posts/{id}/approve`, and `POST /gmb/posts/{id}/publish`,
against the real app + real Postgres/Redis. Mirrors
`test_gmb_reply_publish_api.py`'s seeding/env posture — ALSO monkeypatches
`deps.google_client` (unlike `test_gmb_post_api.py`, which only needs the
AI generator faked), since `publish()` is the first post-workflow method
that calls `GoogleBusinessProfileClient` directly via that shared
dependency.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import app.api.deps as deps
from app.api.v1.posts import (
    post_approve_rate_limit,
    post_edit_rate_limit,
    post_generate_rate_limit,
    post_publish_rate_limit,
)
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.services.ai.post_input import GMBPostGenerationInput, GMBPostGenerationResult
from app.services.location_service import LocationService
from app.services.oauth_service import GmbOAuthService
from app.repositories.oauth_state_repository import OAuthStateRepository
from sendlo_shared.redis import RedisClient
from sendlo_shared.security import create_access_token
from tests.fake_google_client import FakeGoogleBusinessProfileClient

_FAR_FUTURE = datetime(2099, 1, 1, tzinfo=timezone.utc)
_GENERATED_BODY = "We just launched our new winter treatments!"


class _FixedTextGenerator:
    async def generate(self, inputs: GMBPostGenerationInput) -> GMBPostGenerationResult:  # noqa: ARG002
        return GMBPostGenerationResult(
            title="Winter update", body=_GENERATED_BODY, cta_text="Learn more",
            provider="fake", model="fake-1", prompt_tokens=1, completion_tokens=1,
        )


@pytest.fixture
def fake_client() -> FakeGoogleBusinessProfileClient:
    return FakeGoogleBusinessProfileClient()


@pytest.fixture(autouse=True)
def _publish_api_env(monkeypatch, fake_client):
    async def _fake_get_post_generator(settings):  # noqa: ARG001
        return _FixedTextGenerator()

    monkeypatch.setattr(deps, "get_post_generator", _fake_get_post_generator)
    monkeypatch.setattr(deps, "google_client", fake_client)
    monkeypatch.setattr(deps, "redis_client", RedisClient(get_settings().redis_url))
    app.dependency_overrides[post_generate_rate_limit] = lambda: None
    app.dependency_overrides[post_edit_rate_limit] = lambda: None
    app.dependency_overrides[post_approve_rate_limit] = lambda: None
    app.dependency_overrides[post_publish_rate_limit] = lambda: None
    yield
    app.dependency_overrides.pop(post_generate_rate_limit, None)
    app.dependency_overrides.pop(post_edit_rate_limit, None)
    app.dependency_overrides.pop(post_approve_rate_limit, None)
    app.dependency_overrides.pop(post_publish_rate_limit, None)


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


def _seed_enabled_location(user_id: uuid.UUID, client: FakeGoogleBusinessProfileClient) -> dict:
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
            out = {"location_id": str(location.id)}
        await database.dispose()
        return out

    return asyncio.run(_impl())


def _generate_and_approve_via_http(client: TestClient, location_id: str, owner_id: uuid.UUID) -> str:
    gen = client.post(
        f"/api/v1/gmb/locations/{location_id}/posts/generate",
        json={"post_type": "UPDATE"},
        headers=_auth_header(owner_id),
    )
    post_id = gen.json()["data"]["id"]
    client.post(f"/api/v1/gmb/posts/{post_id}/approve", headers=_auth_header(owner_id))
    return post_id


# ----------------------------------------------------------------------
# Owner editing.
# ----------------------------------------------------------------------
def test_edit_requires_authentication():
    with TestClient(app) as client:
        resp = client.put(f"/api/v1/gmb/posts/{uuid.uuid4()}", json={"body": "hi"})
    assert resp.status_code == 401


def test_owner_can_edit_over_http(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id, fake_client)
    with TestClient(app) as client:
        gen = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate",
            json={"post_type": "UPDATE"},
            headers=_auth_header(owner_id),
        )
        post_id = gen.json()["data"]["id"]
        resp = client.put(
            f"/api/v1/gmb/posts/{post_id}",
            json={"title": "New title", "body": "My own carefully written post.", "cta_text": "Call now"},
            headers=_auth_header(owner_id),
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["edited_body"] == "My own carefully written post."
    assert data["workflow_status"] == "EDITED"


def test_non_owner_cannot_edit_over_http(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id, fake_client)
    with TestClient(app) as client:
        gen = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate",
            json={"post_type": "UPDATE"},
            headers=_auth_header(owner_id),
        )
        post_id = gen.json()["data"]["id"]
        resp = client.put(
            f"/api/v1/gmb/posts/{post_id}",
            json={"body": "Hijack attempt"},
            headers=_auth_header(uuid.uuid4()),
        )
    assert resp.status_code == 404


def test_empty_edit_body_is_rejected_over_http(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id, fake_client)
    with TestClient(app) as client:
        gen = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate",
            json={"post_type": "UPDATE"},
            headers=_auth_header(owner_id),
        )
        post_id = gen.json()["data"]["id"]
        resp = client.put(f"/api/v1/gmb/posts/{post_id}", json={"body": ""}, headers=_auth_header(owner_id))
    assert resp.status_code == 422


# ----------------------------------------------------------------------
# Approval.
# ----------------------------------------------------------------------
def test_approve_requires_authentication():
    with TestClient(app) as client:
        resp = client.post(f"/api/v1/gmb/posts/{uuid.uuid4()}/approve")
    assert resp.status_code == 401


def test_owner_can_approve_over_http(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id, fake_client)
    with TestClient(app) as client:
        gen = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate",
            json={"post_type": "UPDATE"},
            headers=_auth_header(owner_id),
        )
        post_id = gen.json()["data"]["id"]
        resp = client.post(f"/api/v1/gmb/posts/{post_id}/approve", headers=_auth_header(owner_id))
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["workflow_status"] == "APPROVED"
    assert data["approved_body"] == _GENERATED_BODY


def test_non_owner_cannot_approve_over_http(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id, fake_client)
    with TestClient(app) as client:
        gen = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate",
            json={"post_type": "UPDATE"},
            headers=_auth_header(owner_id),
        )
        post_id = gen.json()["data"]["id"]
        resp = client.post(f"/api/v1/gmb/posts/{post_id}/approve", headers=_auth_header(uuid.uuid4()))
    assert resp.status_code == 404


# ----------------------------------------------------------------------
# GMB-I3-PHASE-1: approve() state enforcement, over real HTTP + the app's
# own routing/exception-handler stack (not just the service layer).
# ----------------------------------------------------------------------
def test_reapproving_an_already_approved_post_is_rejected_over_http(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id, fake_client)
    with TestClient(app) as client:
        gen = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate",
            json={"post_type": "UPDATE"},
            headers=_auth_header(owner_id),
        )
        post_id = gen.json()["data"]["id"]
        client.post(f"/api/v1/gmb/posts/{post_id}/approve", headers=_auth_header(owner_id))

        resp = client.post(f"/api/v1/gmb/posts/{post_id}/approve", headers=_auth_header(owner_id))
    assert resp.status_code == 409
    body = resp.json()
    assert body["errors"][0]["code"] == "CONFLICT"  # no new error code introduced
    assert "already been approved" in body["message"]


def test_critical_regression_publish_unknown_approve_then_publish_over_http(fake_client):
    """THE primary security/data-integrity regression test for
    GMB-I3-PHASE-1, exercised over the real app/HTTP stack — extends
    `test_ambiguous_publish_outcome_blocks_retry_over_http` (which already
    proves `publish()` alone is blocked from `PUBLISH_UNKNOWN`) with the
    `approve()` bypass step that, before this phase, would have let a
    caller silently walk back out of `PUBLISH_UNKNOWN` and trigger a
    SECOND, blind `create_local_post` call via the very next `publish()`.
    """
    from sendlo_shared.exceptions import ExternalServiceException as _ExternalServiceException

    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id, fake_client)
    location = asyncio.run(_location_resource_for(seeded["location_id"]))
    fake_client.create_local_post_queue[location] = [
        _ExternalServiceException("Google localPosts.create failed: timed out")
    ]
    with TestClient(app) as client:
        post_id = _generate_and_approve_via_http(client, seeded["location_id"], owner_id)

        # Step 1: the one ambiguous publish attempt -> PUBLISH_UNKNOWN.
        first_publish = client.post(f"/api/v1/gmb/posts/{post_id}/publish", headers=_auth_header(owner_id))
        assert first_publish.status_code == 502
        get_resp = client.get(f"/api/v1/gmb/posts/{post_id}", headers=_auth_header(owner_id))
        assert get_resp.json()["data"]["workflow_status"] == "PUBLISH_UNKNOWN"

        # Step 2/3: POST /approve -> 409, not the silent APPROVED flip the
        # old, unguarded behavior would have produced.
        approve_resp = client.post(f"/api/v1/gmb/posts/{post_id}/approve", headers=_auth_header(owner_id))
        assert approve_resp.status_code == 409
        assert "manual verification" in approve_resp.json()["message"]

        # Step 4/5: state is still PUBLISH_UNKNOWN; no resource id exists
        # (the response schema deliberately never exposes
        # `google_post_resource_id` directly — its ABSENCE from creating a
        # new post is what the next assertion below proves instead).
        get_resp_2 = client.get(f"/api/v1/gmb/posts/{post_id}", headers=_auth_header(owner_id))
        assert get_resp_2.json()["data"]["workflow_status"] == "PUBLISH_UNKNOWN"

        # Step 7/8: POST /publish is STILL rejected — the rejected approve
        # never advanced the state machine.
        second_publish = client.post(f"/api/v1/gmb/posts/{post_id}/publish", headers=_auth_header(owner_id))
        assert second_publish.status_code == 409
        assert "manual verification" in second_publish.json()["message"]

    # Step 9: `create_local_post` was called exactly ONCE across the whole
    # generate -> approve -> publish -> approve(rejected) -> publish(rejected)
    # sequence — never a second, duplicate create.
    assert fake_client.create_local_post_calls == 1


# ----------------------------------------------------------------------
# Publishing.
# ----------------------------------------------------------------------
def test_publish_requires_authentication():
    with TestClient(app) as client:
        resp = client.post(f"/api/v1/gmb/posts/{uuid.uuid4()}/publish")
    assert resp.status_code == 401


def test_owner_can_publish_over_http(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id, fake_client)
    with TestClient(app) as client:
        post_id = _generate_and_approve_via_http(client, seeded["location_id"], owner_id)
        resp = client.post(f"/api/v1/gmb/posts/{post_id}/publish", headers=_auth_header(owner_id))
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["workflow_status"] == "PUBLISHED"
    assert data["published_at"] is not None


def test_ambiguous_publish_outcome_blocks_retry_over_http(fake_client):
    """GMB-6 FIX-A end-to-end: an ambiguous CREATE failure over HTTP
    surfaces as 502, and the owner's next click on Publish is rejected
    (409), never a silent second `create_local_post` call."""
    from sendlo_shared.exceptions import ExternalServiceException as _ExternalServiceException

    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id, fake_client)
    # Fetched BEFORE opening the TestClient block — calling `asyncio.run`
    # mid-way through an open `with TestClient(...)` block hands the DB
    # engine's pooled connection to a second, different event loop (same
    # cross-loop hazard `test_reviews_api.py`'s own fixtures document).
    location = asyncio.run(_location_resource_for(seeded["location_id"]))
    fake_client.create_local_post_queue[location] = [
        _ExternalServiceException("Google localPosts.create failed: timed out")
    ]
    with TestClient(app) as client:
        post_id = _generate_and_approve_via_http(client, seeded["location_id"], owner_id)

        first = client.post(f"/api/v1/gmb/posts/{post_id}/publish", headers=_auth_header(owner_id))
        assert first.status_code == 502

        get_resp = client.get(f"/api/v1/gmb/posts/{post_id}", headers=_auth_header(owner_id))
        assert get_resp.json()["data"]["workflow_status"] == "PUBLISH_UNKNOWN"

        second = client.post(f"/api/v1/gmb/posts/{post_id}/publish", headers=_auth_header(owner_id))
        assert second.status_code == 409
    assert fake_client.create_local_post_calls == 1


async def _location_resource_for(location_id: str) -> str:
    async with database.session_scope() as session:
        location = await GmbLocationRepository(session).get_by_id(uuid.UUID(location_id))
        resource = location.google_location_resource
    await database.dispose()
    return resource


def test_non_owner_cannot_publish_over_http(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id, fake_client)
    with TestClient(app) as client:
        post_id = _generate_and_approve_via_http(client, seeded["location_id"], owner_id)
        resp = client.post(f"/api/v1/gmb/posts/{post_id}/publish", headers=_auth_header(uuid.uuid4()))
    assert resp.status_code == 404


def test_generated_only_post_cannot_publish_over_http(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id, fake_client)
    with TestClient(app) as client:
        gen = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate",
            json={"post_type": "UPDATE"},
            headers=_auth_header(owner_id),
        )
        post_id = gen.json()["data"]["id"]
        resp = client.post(f"/api/v1/gmb/posts/{post_id}/publish", headers=_auth_header(owner_id))
    assert resp.status_code == 409


def test_offer_post_publish_is_rejected_over_http(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id, fake_client)
    with TestClient(app) as client:
        gen = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate",
            json={"post_type": "OFFER", "offer_details": "20% off this week"},
            headers=_auth_header(owner_id),
        )
        post_id = gen.json()["data"]["id"]
        client.post(f"/api/v1/gmb/posts/{post_id}/approve", headers=_auth_header(owner_id))
        resp = client.post(f"/api/v1/gmb/posts/{post_id}/publish", headers=_auth_header(owner_id))
    assert resp.status_code == 502


def test_publish_ignores_and_does_not_require_a_request_body(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id, fake_client)
    with TestClient(app) as client:
        post_id = _generate_and_approve_via_http(client, seeded["location_id"], owner_id)
        resp = client.post(
            f"/api/v1/gmb/posts/{post_id}/publish",
            json={"summary": "an injected, unapproved comment"},
            headers=_auth_header(owner_id),
        )
    assert resp.status_code == 200, resp.text
    _location_resource, payload = fake_client.create_local_post_call_log[-1]
    assert payload["summary"] == _GENERATED_BODY


def test_publish_is_rate_limited(fake_client):
    app.dependency_overrides.pop(post_publish_rate_limit, None)
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id, fake_client)
    try:
        with TestClient(app) as client:
            post_ids = []
            for _ in range(11):
                gen = client.post(
                    f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate",
                    json={"post_type": "UPDATE"},
                    headers=_auth_header(owner_id),
                )
                pid = gen.json()["data"]["id"]
                client.post(f"/api/v1/gmb/posts/{pid}/approve", headers=_auth_header(owner_id))
                post_ids.append(pid)
            responses = [
                client.post(f"/api/v1/gmb/posts/{pid}/publish", headers=_auth_header(owner_id))
                for pid in post_ids
            ]
        assert responses[-1].status_code == 429
        assert all(r.status_code == 200 for r in responses[:10])
    finally:
        app.dependency_overrides[post_publish_rate_limit] = lambda: None


def test_publish_response_never_carries_tokens_or_raw_google_data(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id, fake_client)
    with TestClient(app) as client:
        post_id = _generate_and_approve_via_http(client, seeded["location_id"], owner_id)
        resp = client.post(f"/api/v1/gmb/posts/{post_id}/publish", headers=_auth_header(owner_id))
    body = resp.text
    assert "access_token" not in body
    assert "refresh_token" not in body
    assert "fake-access-token" not in body
    data = resp.json()["data"]
    assert "input_hash" not in data
    assert "input_snapshot" not in data


# ----------------------------------------------------------------------
# GMB-8: structured callToAction (OWNER-INPUT-ONLY), over HTTP.
# ----------------------------------------------------------------------
def test_invalid_cta_action_type_is_422_over_http(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id, fake_client)
    with TestClient(app) as client:
        gen = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate",
            json={"post_type": "UPDATE"},
            headers=_auth_header(owner_id),
        )
        post_id = gen.json()["data"]["id"]
        resp = client.put(
            f"/api/v1/gmb/posts/{post_id}",
            json={"body": "Order today.", "cta_action_type": "GET_OFFER", "cta_url": "https://example.com"},
            headers=_auth_header(owner_id),
        )
    assert resp.status_code == 422


def test_call_cta_with_url_is_rejected_over_http(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id, fake_client)
    with TestClient(app) as client:
        gen = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate",
            json={"post_type": "UPDATE"},
            headers=_auth_header(owner_id),
        )
        post_id = gen.json()["data"]["id"]
        resp = client.put(
            f"/api/v1/gmb/posts/{post_id}",
            json={"body": "Call us today.", "cta_action_type": "CALL", "cta_url": "https://example.com"},
            headers=_auth_header(owner_id),
        )
    assert resp.status_code == 422


def test_owner_can_edit_structured_cta_over_http(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id, fake_client)
    with TestClient(app) as client:
        gen = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate",
            json={"post_type": "UPDATE"},
            headers=_auth_header(owner_id),
        )
        post_id = gen.json()["data"]["id"]
        resp = client.put(
            f"/api/v1/gmb/posts/{post_id}",
            json={
                "body": "Book your table today.",
                "cta_text": "Book now",
                "cta_action_type": "BOOK",
                "cta_url": "https://example.com/book",
            },
            headers=_auth_header(owner_id),
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["edited_cta_action_type"] == "BOOK"
    assert data["edited_cta_url"] == "https://example.com/book"


def test_update_publish_with_cta_over_http(fake_client):
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id, fake_client)
    with TestClient(app) as client:
        gen = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate",
            json={"post_type": "UPDATE"},
            headers=_auth_header(owner_id),
        )
        post_id = gen.json()["data"]["id"]
        client.put(
            f"/api/v1/gmb/posts/{post_id}",
            json={
                "body": "Shop our new collection.",
                "cta_text": "Shop now",
                "cta_action_type": "SHOP",
                "cta_url": "https://example.com/shop",
            },
            headers=_auth_header(owner_id),
        )
        client.post(f"/api/v1/gmb/posts/{post_id}/approve", headers=_auth_header(owner_id))
        resp = client.post(f"/api/v1/gmb/posts/{post_id}/publish", headers=_auth_header(owner_id))
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["workflow_status"] == "PUBLISHED"
    assert data["approved_cta_action_type"] == "SHOP"
    assert data["approved_cta_url"] == "https://example.com/shop"
    _location_resource, payload = fake_client.create_local_post_call_log[-1]
    assert payload["callToAction"] == {"actionType": "SHOP", "url": "https://example.com/shop"}


def test_ambiguous_publish_with_cta_blocks_retry_over_http(fake_client):
    """Extends `test_ambiguous_publish_outcome_blocks_retry_over_http` to
    confirm the PUBLISH_UNKNOWN lockout invariant is unaffected by a
    structured CTA being involved in the ambiguous attempt."""
    from sendlo_shared.exceptions import ExternalServiceException as _ExternalServiceException

    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id, fake_client)
    location = asyncio.run(_location_resource_for(seeded["location_id"]))
    fake_client.create_local_post_queue[location] = [
        _ExternalServiceException("Google localPosts.create failed: timed out")
    ]
    with TestClient(app) as client:
        gen = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate",
            json={"post_type": "UPDATE"},
            headers=_auth_header(owner_id),
        )
        post_id = gen.json()["data"]["id"]
        client.put(
            f"/api/v1/gmb/posts/{post_id}",
            json={
                "body": "Order today.", "cta_text": "Order now",
                "cta_action_type": "ORDER", "cta_url": "https://example.com/order",
            },
            headers=_auth_header(owner_id),
        )
        client.post(f"/api/v1/gmb/posts/{post_id}/approve", headers=_auth_header(owner_id))

        first = client.post(f"/api/v1/gmb/posts/{post_id}/publish", headers=_auth_header(owner_id))
        assert first.status_code == 502

        second = client.post(f"/api/v1/gmb/posts/{post_id}/publish", headers=_auth_header(owner_id))
        assert second.status_code == 409
    assert fake_client.create_local_post_calls == 1


def test_failed_post_with_google_copy_refuses_edit_and_discard_over_http(fake_client):
    """POST-SAFE-1 over HTTP: the flag is exposed, edit and discard answer 409
    GOOGLE_POST_MAY_EXIST, and nothing changes."""
    from app.api.v1.posts import post_discard_rate_limit

    app.dependency_overrides[post_discard_rate_limit] = lambda: None
    try:
        owner_id = uuid.uuid4()
        seeded = _seed_enabled_location(owner_id, fake_client)
        location = asyncio.run(_location_resource_for(seeded["location_id"]))
        fake_client.create_local_post_queue[location] = [
            {"name": f"{location}/localPosts/copy-1", "summary": "Not what was approved", "state": "LIVE"}
        ]
        with TestClient(app) as client:
            post_id = _generate_and_approve_via_http(client, seeded["location_id"], owner_id)
            assert client.post(f"/api/v1/gmb/posts/{post_id}/publish", headers=_auth_header(owner_id)).status_code == 502

            before = client.get(f"/api/v1/gmb/posts/{post_id}", headers=_auth_header(owner_id)).json()["data"]
            assert before["workflow_status"] == "PUBLISH_FAILED"
            assert before["google_post_may_exist"] is True

            edit = client.put(f"/api/v1/gmb/posts/{post_id}", json={"body": "A different version."}, headers=_auth_header(owner_id))
            assert edit.status_code == 409
            assert edit.json()["errors"][0]["reason"] == "GOOGLE_POST_MAY_EXIST"

            discard = client.post(f"/api/v1/gmb/posts/{post_id}/discard", headers=_auth_header(owner_id))
            assert discard.status_code == 409
            assert discard.json()["errors"][0]["reason"] == "GOOGLE_POST_MAY_EXIST"

            after = client.get(f"/api/v1/gmb/posts/{post_id}", headers=_auth_header(owner_id)).json()["data"]
            assert after["workflow_status"] == "PUBLISH_FAILED"
            assert after["google_post_may_exist"] is True
        assert fake_client.create_local_post_calls == 1
    finally:
        app.dependency_overrides.pop(post_discard_rate_limit, None)
