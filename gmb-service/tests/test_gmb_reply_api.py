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
from app.api.v1.reply import reply_approve_rate_limit, reply_edit_rate_limit, reply_generate_rate_limit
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
    app.dependency_overrides[reply_edit_rate_limit] = lambda: None
    app.dependency_overrides[reply_approve_rate_limit] = lambda: None
    yield
    app.dependency_overrides.pop(reply_generate_rate_limit, None)
    app.dependency_overrides.pop(reply_edit_rate_limit, None)
    app.dependency_overrides.pop(reply_approve_rate_limit, None)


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


def test_generation_is_rate_limited():
    """GMB-4 Step 23/item 9: the existing AI-generation rate limit must be
    RETAINED, not weakened by anything GMB-4 adds. Uses plain (non-
    regenerate) `POST .../reply` repeatedly — idempotent-unless-regenerate,
    so it never touches `gmb_reply_ai_max_attempts_per_review`'s cap
    (default 5), which `/regenerate` would hit long before 20 requests."""
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id)
    app.dependency_overrides.pop(reply_generate_rate_limit, None)
    try:
        with TestClient(app) as client:
            responses = [
                client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id))
                for _ in range(21)
            ]
        assert responses[-1].status_code == 429
        assert all(r.status_code == 200 for r in responses[:20])
    finally:
        app.dependency_overrides[reply_generate_rate_limit] = lambda: None


# ----------------------------------------------------------------------
# GMB-4: owner editing.
# ----------------------------------------------------------------------
def test_edit_requires_authentication():
    with TestClient(app) as client:
        resp = client.put(f"/api/v1/gmb/reviews/{uuid.uuid4()}/reply", json={"reply_text": "hi"})
    assert resp.status_code == 401


def test_owner_can_edit_over_http():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id)
    with TestClient(app) as client:
        client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id))
        resp = client.put(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply",
            json={"reply_text": "My own carefully written reply."},
            headers=_auth_header(owner_id),
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]["reply"]
    assert data["reply_text"] == "My own carefully written reply."
    assert data["workflow_status"] == "EDITED"


def test_non_owner_cannot_edit_over_http():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id)
    with TestClient(app) as client:
        client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id))
        resp = client.put(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply",
            json={"reply_text": "Hijack attempt"},
            headers=_auth_header(uuid.uuid4()),
        )
    assert resp.status_code == 404


def test_empty_edit_is_rejected_over_http():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id)
    with TestClient(app) as client:
        client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id))
        resp = client.put(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply",
            json={"reply_text": ""},
            headers=_auth_header(owner_id),
        )
    assert resp.status_code == 422


def test_oversized_edit_is_rejected_over_http():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id)
    max_chars = get_settings().gmb_reply_ai_output_max_chars
    with TestClient(app) as client:
        client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id))
        resp = client.put(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply",
            json={"reply_text": "x" * (max_chars + 1)},
            headers=_auth_header(owner_id),
        )
    assert resp.status_code == 422


def test_edit_is_rate_limited():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id)
    app.dependency_overrides.pop(reply_edit_rate_limit, None)
    try:
        # Setup (generate) AND the edit loop share ONE TestClient block —
        # crossing blocks would hand the monkeypatched Redis client's
        # connection to a second, different event loop mid-test (each
        # `with TestClient(...)` gets its own), which silently breaks the
        # `gmb-reply-gen:{review_id}` lock's acquire/release pairing (see
        # `_reply_api_env`'s own "Fresh Redis client per test" comment for
        # the identical reasoning applied to test ISOLATION instead).
        with TestClient(app) as client:
            client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id))
            responses = [
                client.put(
                    f"/api/v1/gmb/reviews/{seeded['review_id']}/reply",
                    json={"reply_text": f"Edit number {i}"},
                    headers=_auth_header(owner_id),
                )
                for i in range(31)
            ]
        assert responses[-1].status_code == 429
        assert all(r.status_code == 200 for r in responses[:30])
    finally:
        app.dependency_overrides[reply_edit_rate_limit] = lambda: None


# ----------------------------------------------------------------------
# GMB-4: approval.
# ----------------------------------------------------------------------
def test_approve_requires_authentication():
    with TestClient(app) as client:
        resp = client.post(f"/api/v1/gmb/reviews/{uuid.uuid4()}/reply/approve")
    assert resp.status_code == 401


def test_owner_can_approve_over_http():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id)
    with TestClient(app) as client:
        client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id))
        resp = client.post(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/approve", headers=_auth_header(owner_id)
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]["reply"]
    assert data["workflow_status"] == "APPROVED"
    assert data["approved_text"] == "Thank you so much for your kind review!"


def test_non_owner_cannot_approve_over_http():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id)
    with TestClient(app) as client:
        client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id))
        resp = client.post(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/approve", headers=_auth_header(uuid.uuid4())
        )
    assert resp.status_code == 404


def test_reapproving_an_already_approved_reply_is_rejected_over_http():
    """GMB-I3-PHASE-2, over the real HTTP/app stack: `POST .../reply/
    approve` from an already-`APPROVED` reply (an invalid state per
    `_APPROVABLE_WORKFLOW_STATES = {GENERATED, EDITED}`) must be rejected
    with `409 CONFLICT`, never silently re-freeze the approval."""
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id)
    with TestClient(app) as client:
        client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id))
        client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/approve", headers=_auth_header(owner_id))

        resp = client.post(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/approve", headers=_auth_header(owner_id)
        )
    assert resp.status_code == 409
    body = resp.json()
    assert body["errors"][0]["code"] == "CONFLICT"  # no new error code introduced
    assert "already been approved" in body["message"]


def test_regenerate_after_approval_is_conflict_over_http():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id)
    with TestClient(app) as client:
        client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id))
        client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/approve", headers=_auth_header(owner_id))
        resp = client.post(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/regenerate", headers=_auth_header(owner_id)
        )
    assert resp.status_code == 409


def test_approve_is_rate_limited():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id)
    app.dependency_overrides.pop(reply_approve_rate_limit, None)
    try:
        # Same single-TestClient-block requirement as `test_edit_is_rate_
        # limited` above — see its comment.
        with TestClient(app) as client:
            client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id))
            responses = []
            for i in range(31):
                if i > 0:
                    # GMB-I3-PHASE-2: a second bare approve on an already-
                    # `APPROVED` reply now correctly gets 409, not 200 — so
                    # keep the reply in an approvable state (EDITED) before
                    # every subsequent call. `reply_edit_rate_limit` stays
                    # bypassed by the autouse fixture for this whole test
                    # (only `reply_approve_rate_limit` is restored above),
                    # so this never competes with the approve rate limit
                    # under test.
                    client.put(
                        f"/api/v1/gmb/reviews/{seeded['review_id']}/reply",
                        json={"reply_text": f"Edited draft #{i}."},
                        headers=_auth_header(owner_id),
                    )
                responses.append(
                    client.post(
                        f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/approve", headers=_auth_header(owner_id)
                    )
                )
        assert responses[-1].status_code == 429
        assert all(r.status_code == 200 for r in responses[:30])
    finally:
        app.dependency_overrides[reply_approve_rate_limit] = lambda: None


# ----------------------------------------------------------------------
# GMB-4: response safety.
# ----------------------------------------------------------------------
def test_reply_responses_never_carry_tokens_or_raw_prompts():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id)
    with TestClient(app) as client:
        gen = client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id))
        edit = client.put(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply",
            json={"reply_text": "A safe edited reply."},
            headers=_auth_header(owner_id),
        )
        approve = client.post(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/approve", headers=_auth_header(owner_id)
        )
    for resp in (gen, edit, approve):
        body = resp.text
        assert "access_token" not in body
        assert "refresh_token" not in body
        assert "fake-access-token" not in body
        data = resp.json()["data"]["reply"]
        assert "input_hash" not in data
        assert "input_snapshot" not in data
        assert "prompt" not in data


# ----------------------------------------------------------------------
# GMB-9C: provenance fields exposed on the reply response (generate/edit/
# approve; publish-path exposure is in test_gmb_reply_publish_api.py,
# which is the file that correctly fakes `deps.google_client`).
# ----------------------------------------------------------------------
def test_reply_response_exposes_provenance_fields_through_generate_and_approve():
    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location_with_review(owner_id)
    with TestClient(app) as client:
        gen = client.post(f"/api/v1/gmb/reviews/{seeded['review_id']}/reply", headers=_auth_header(owner_id))
        gen_data = gen.json()["data"]["reply"]
        assert gen_data["origin"] == "OWNER"
        assert gen_data["approved_by"] is None
        assert gen_data["published_text"] is None

        approve = client.post(
            f"/api/v1/gmb/reviews/{seeded['review_id']}/reply/approve", headers=_auth_header(owner_id)
        )
    approve_data = approve.json()["data"]["reply"]
    assert approve_data["origin"] == "OWNER"
    assert approve_data["approved_by"] == "OWNER"
    assert approve_data["published_text"] is None
