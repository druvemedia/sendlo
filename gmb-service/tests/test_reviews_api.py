"""GMB-3: end-to-end HTTP tests for `/gmb/locations/{id}/reviews`,
`/gmb/reviews/{id}`, and `/gmb/locations/{id}/sync`, against the real app +
real Postgres/Redis. No dedicated API-level test file existed for this
router before GMB-3 — `test_review_query_service.py` already covers the
service layer directly; this file covers ownership, rate limiting, and
response-schema safety at the HTTP boundary, mirroring
`test_locations_api.py`'s seeding/env posture.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import app.api.deps as deps
import app.api.v1.locations as locations_router
import app.api.v1.reviews as reviews_router
from app.core.config import get_settings
from app.db.session import database
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_review_repository import GmbReviewRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.main import app
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.redis import RedisClient
from sendlo_shared.security import create_access_token
from tests.fake_google_client import FakeGoogleBusinessProfileClient


@pytest.fixture(autouse=True)
def _reviews_api_env(monkeypatch):
    fresh_redis = RedisClient(get_settings().redis_url)
    monkeypatch.setattr(deps, "redis_client", fresh_redis)
    monkeypatch.setattr(locations_router, "redis_client", fresh_redis)
    monkeypatch.setattr(reviews_router, "redis_client", fresh_redis)
    # The app's lifespan closes `app.main.redis_client` on TestClient exit. Left as the process-wide singleton, it
    # can hold a connection from an earlier test's (now closed) event loop -> "Event loop is closed" on close();
    # see conftest.safe_close_redis_client. Give the lifespan this test's own client, like the routers above.
    import app.core.redis as core_redis
    import app.main as main_module

    monkeypatch.setattr(main_module, "redis_client", fresh_redis)
    # The rate-limit dependencies captured the shared singleton at import. Drop its pooled connections (sync,
    # no loop calls — connections from a destroyed loop are dead anyway) so none leak in from earlier tests...
    core_redis.redis_client._pool.reset()
    app.dependency_overrides[locations_router.discover_locations_rate_limit] = lambda: None
    app.dependency_overrides[locations_router.enable_location_rate_limit] = lambda: None
    app.dependency_overrides[locations_router.disable_location_rate_limit] = lambda: None
    app.dependency_overrides[reviews_router.manual_sync_rate_limit] = lambda: None
    yield
    core_redis.redis_client._pool.reset()  # ...or out to later tests from this file's TestClient loops.
    app.dependency_overrides.pop(locations_router.discover_locations_rate_limit, None)
    app.dependency_overrides.pop(locations_router.enable_location_rate_limit, None)
    app.dependency_overrides.pop(locations_router.disable_location_rate_limit, None)
    app.dependency_overrides.pop(reviews_router.manual_sync_rate_limit, None)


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


def _seed_location_with_review(user_id: uuid.UUID) -> tuple[str, str, uuid.UUID]:
    """Real-commits (not the rolled-back `db_session` fixture) a connected
    account, an enabled location, and one synced review — returns
    (location_id, review_id, account_id) as strings/UUID for cleanup."""

    async def _impl() -> tuple[str, str, uuid.UUID]:
        client = FakeGoogleBusinessProfileClient()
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

            from app.services.location_service import LocationService

            location_service = LocationService(
                settings=get_settings(),
                gmb_account_repo=GmbAccountRepository(session),
                gmb_location_repo=GmbLocationRepository(session),
                google_client=client,
                oauth_service=oauth_service,
            )
            locations = await location_service.discover_locations(user_id=user_id, account_id=account.id)
            location = await location_service.enable_location(user_id=user_id, location_id=locations[0].id)

            review_repo = GmbReviewRepository(session)
            now = datetime.now(timezone.utc)
            from datetime import timedelta

            review, _, _ = await review_repo.upsert_from_google(
                gmb_location_id=location.id,
                google_review_id="rev-1",
                google_review_resource=f"{location.google_location_resource}/reviews/rev-1",
                reviewer_display_name="Jane D.",
                reviewer_profile_photo_url=None,
                reviewer_anonymous=False,
                star_rating=5,
                comment="Great!",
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
            location_id = str(location.id)
            review_id = str(review.id)
            account_id = account.id
        await database.dispose()
        return location_id, review_id, account_id

    return asyncio.run(_impl())


def _cleanup(account_id: uuid.UUID) -> None:
    async def _impl() -> None:
        from sqlalchemy import delete, select

        from app.models.gmb_account import GmbAccount
        from app.models.gmb_location import GmbLocation
        from app.models.gmb_review import GmbReview

        async with database.session_scope() as session:
            location_ids_subquery = select(GmbLocation.id).where(GmbLocation.gmb_account_id == account_id)
            await session.execute(delete(GmbReview).where(GmbReview.gmb_location_id.in_(location_ids_subquery)))
            await session.execute(delete(GmbLocation).where(GmbLocation.gmb_account_id == account_id))
            await session.execute(delete(GmbAccount).where(GmbAccount.id == account_id))
        await database.dispose()

    asyncio.run(_impl())


# ----------------------------------------------------------------------
# Ownership (Step 19 items 42-44)
# ----------------------------------------------------------------------
def test_owner_can_list_own_location_reviews_over_http():
    owner_id = uuid.uuid4()
    location_id, review_id, account_id = _seed_location_with_review(owner_id)
    try:
        with TestClient(app) as client:
            resp = client.get(f"/api/v1/gmb/locations/{location_id}/reviews", headers=_auth_header(owner_id))
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"][0]["id"] == review_id
    finally:
        _cleanup(account_id)


def test_other_user_cannot_list_reviews_for_someone_elses_location():
    owner_id = uuid.uuid4()
    location_id, _review_id, account_id = _seed_location_with_review(owner_id)
    try:
        intruder_id = uuid.uuid4()
        with TestClient(app) as client:
            resp = client.get(f"/api/v1/gmb/locations/{location_id}/reviews", headers=_auth_header(intruder_id))
        assert resp.status_code == 404
    finally:
        _cleanup(account_id)


def test_other_user_cannot_get_someone_elses_review_by_internal_id():
    """Confirms a client cannot bypass ownership merely by knowing another
    user's internal review UUID (GMB-3's own resource identifiers cannot
    "bypass local ownership" requirement)."""
    owner_id = uuid.uuid4()
    _location_id, review_id, account_id = _seed_location_with_review(owner_id)
    try:
        intruder_id = uuid.uuid4()
        with TestClient(app) as client:
            resp = client.get(f"/api/v1/gmb/reviews/{review_id}", headers=_auth_header(intruder_id))
        assert resp.status_code == 404
    finally:
        _cleanup(account_id)


def test_other_user_cannot_request_sync_for_someone_elses_location():
    owner_id = uuid.uuid4()
    location_id, _review_id, account_id = _seed_location_with_review(owner_id)
    try:
        intruder_id = uuid.uuid4()
        with TestClient(app) as client:
            resp = client.post(f"/api/v1/gmb/locations/{location_id}/sync", headers=_auth_header(intruder_id))
        assert resp.status_code == 404
    finally:
        _cleanup(account_id)


def test_reviews_endpoints_require_authentication():
    with TestClient(app) as client:
        assert client.get(f"/api/v1/gmb/locations/{uuid.uuid4()}/reviews").status_code == 401
        assert client.get(f"/api/v1/gmb/reviews/{uuid.uuid4()}").status_code == 401
        assert client.post(f"/api/v1/gmb/locations/{uuid.uuid4()}/sync").status_code == 401


# ----------------------------------------------------------------------
# Manual sync: rate limiting (Step 13/15 gap closed by GMB-3) + it queues
# rather than syncing inline.
# ----------------------------------------------------------------------
def test_manual_sync_queues_without_calling_google_inline():
    """Case 8: the success envelope is exactly `data: null`, message `"Review sync queued"` — unchanged
    by GMB-HARDEN-I1 Phase 2."""
    owner_id = uuid.uuid4()
    location_id, _review_id, account_id = _seed_location_with_review(owner_id)
    try:
        with TestClient(app) as client:
            resp = client.post(f"/api/v1/gmb/locations/{location_id}/sync", headers=_auth_header(owner_id))
        body = resp.json()
        assert resp.status_code == 200, resp.text
        assert body["message"] == "Review sync queued"
        assert body["data"] is None
    finally:
        _cleanup(account_id)


def test_manual_sync_makes_discovery_immediately_reflect_pending():
    """Case 10: the SAME `GmbLocationResponse` schema `GET /accounts/{id}/locations` serializes through
    shows PENDING right after a successful queue — before any worker pass runs. Goes through the
    schema directly (not the discovery HTTP endpoint itself): that endpoint calls Google live, and
    `deps.google_client` is only faked inside `_seed_location_with_review`'s own directly-constructed
    services, not process-wide (same constraint `test_location_response_exposes_review_sync_status_fields`
    documents above) — reading the row back and validating it through the response schema is the
    equivalent, achievable check within that constraint."""
    owner_id = uuid.uuid4()
    location_id, _review_id, account_id = _seed_location_with_review(owner_id)
    try:
        with TestClient(app) as client:
            sync_resp = client.post(f"/api/v1/gmb/locations/{location_id}/sync", headers=_auth_header(owner_id))
        assert sync_resp.status_code == 200, sync_resp.text

        async def _read_back() -> str:
            from app.schemas.location import GmbLocationResponse

            async with database.session_scope() as session:
                location = await GmbLocationRepository(session).get_by_id(uuid.UUID(location_id))
                result = GmbLocationResponse.model_validate(location).model_dump(mode="json")["review_sync_status"]
            await database.dispose()
            return result

        assert asyncio.run(_read_back()) == "PENDING"
    finally:
        _cleanup(account_id)


def test_manual_sync_on_a_disabled_location_is_409_and_does_not_queue():
    """Case 5 at the HTTP boundary — the existing `/disable` endpoint, then sync."""
    owner_id = uuid.uuid4()
    location_id, _review_id, account_id = _seed_location_with_review(owner_id)
    try:
        with TestClient(app) as client:
            disable_resp = client.post(f"/api/v1/gmb/locations/{location_id}/disable", headers=_auth_header(owner_id))
            assert disable_resp.status_code == 200, disable_resp.text
            sync_resp = client.post(f"/api/v1/gmb/locations/{location_id}/sync", headers=_auth_header(owner_id))
        body = sync_resp.json()
        assert sync_resp.status_code == 409
        assert body["success"] is False
        assert body["errors"] == [{"code": "CONFLICT", "message": "This location can't be synced right now"}]
    finally:
        _cleanup(account_id)


def test_manual_sync_on_a_disconnected_account_is_409_and_does_not_queue():
    """Case 6 at the HTTP boundary. A direct DB flip, not the real `/disconnect` endpoint: that endpoint
    calls Google live to revoke the token (`GmbOAuthService.disconnect`), and `deps.google_client` isn't
    faked process-wide in this file (see the discovery test above) — flipping `connected` directly is
    the same end state that endpoint produces, without the live call."""
    owner_id = uuid.uuid4()
    location_id, _review_id, account_id = _seed_location_with_review(owner_id)

    async def _disconnect() -> None:
        from sqlalchemy import update

        from app.models.gmb_account import GmbAccount

        async with database.session_scope() as session:
            await session.execute(update(GmbAccount).where(GmbAccount.id == account_id).values(connected=False))
            await session.commit()
        await database.dispose()

    asyncio.run(_disconnect())
    try:
        with TestClient(app) as client:
            sync_resp = client.post(f"/api/v1/gmb/locations/{location_id}/sync", headers=_auth_header(owner_id))
        body = sync_resp.json()
        assert sync_resp.status_code == 409
        assert body["errors"] == [{"code": "CONFLICT", "message": "This location can't be synced right now"}]
    finally:
        _cleanup(account_id)


def test_manual_sync_with_missing_google_location_resource_is_409_and_does_not_queue():
    """Case 7 at the HTTP boundary — mirrors an expired-Content location via a direct DB update (the
    same posture `test_locations_api.py` uses for its own equivalent fixups)."""
    owner_id = uuid.uuid4()
    location_id, _review_id, account_id = _seed_location_with_review(owner_id)

    async def _clear_resource() -> None:
        from sqlalchemy import update

        from app.models.gmb_location import GmbLocation

        async with database.session_scope() as session:
            await session.execute(
                update(GmbLocation).where(GmbLocation.id == uuid.UUID(location_id)).values(google_location_resource=None)
            )
            await session.commit()
        await database.dispose()

    asyncio.run(_clear_resource())
    try:
        with TestClient(app) as client:
            sync_resp = client.post(f"/api/v1/gmb/locations/{location_id}/sync", headers=_auth_header(owner_id))
        body = sync_resp.json()
        assert sync_resp.status_code == 409
        assert body["errors"] == [{"code": "CONFLICT", "message": "This location can't be synced right now"}]
    finally:
        _cleanup(account_id)


def test_manual_sync_is_rate_limited():
    owner_id = uuid.uuid4()
    location_id, _review_id, account_id = _seed_location_with_review(owner_id)
    app.dependency_overrides.pop(reviews_router.manual_sync_rate_limit, None)
    # The limiter counts per client IP ("testclient" for every TestClient) in a real Redis that outlives the test:
    # requests from an earlier run within the 60 s window would otherwise eat this test's quota. Start from zero.
    import redis

    redis.Redis.from_url(get_settings().redis_url).delete("ratelimit:gmb-reviews-sync:testclient")
    try:
        with TestClient(app) as client:
            responses = [
                client.post(f"/api/v1/gmb/locations/{location_id}/sync", headers=_auth_header(owner_id))
                for _ in range(31)
            ]
        assert responses[-1].status_code == 429
        assert all(r.status_code == 200 for r in responses[:30])
    finally:
        _cleanup(account_id)


# ----------------------------------------------------------------------
# Response schema safety (Step 16/22): never a token, never a raw Google
# response, never an internal-only field.
# ----------------------------------------------------------------------
def test_review_response_never_carries_token_or_internal_fields():
    owner_id = uuid.uuid4()
    location_id, _review_id, account_id = _seed_location_with_review(owner_id)
    try:
        with TestClient(app) as client:
            resp = client.get(f"/api/v1/gmb/locations/{location_id}/reviews", headers=_auth_header(owner_id))
        body = resp.text
        assert "access_token" not in body
        assert "refresh_token" not in body
        assert "fake-access-token" not in body
        review = resp.json()["data"][0]
        assert "google_review_resource" not in review
        assert "google_policy_violation" not in review
    finally:
        _cleanup(account_id)


def test_location_response_exposes_review_sync_status_fields():
    """GMB-3: `GmbLocationResponse` now surfaces `review_sync_status`/
    `last_review_sync_at`/`next_review_sync_at`/`last_review_sync_error` —
    closes the observability gap Step 16 called out (no way to see review
    sync health via the existing location API). Uses `/disable` (already
    enabled by `_seed_location_with_review`) rather than `/enable`, since
    `/enable` would trigger a REAL (unmocked) profile-sync Google call over
    HTTP here — `deps.google_client` is only faked inside the seeding
    helper's own directly-constructed services, not process-wide."""
    owner_id = uuid.uuid4()
    location_id, _review_id, account_id = _seed_location_with_review(owner_id)
    try:
        with TestClient(app) as client:
            resp = client.post(f"/api/v1/gmb/locations/{location_id}/disable", headers=_auth_header(owner_id))
        data = resp.json()["data"]
        assert "review_sync_status" in data
        assert "last_review_sync_at" in data
        assert "next_review_sync_at" in data
        assert "last_review_sync_error" in data
        assert data["review_sync_status"] == "PENDING"  # never synced by the worker yet
    finally:
        _cleanup(account_id)


# ----------------------------------------------------------------------
# GMB-9A: reviewer profile photo + media in the response
# ----------------------------------------------------------------------
def _update_review(review_id: str, **fields) -> None:
    """Directly rewrites columns on a seeded review (committed), to stage
    media / anonymous-reviewer / expiry states the seeding helper does not
    parameterize."""

    async def _impl() -> None:
        from sqlalchemy import update

        from app.models.gmb_review import GmbReview

        async with database.session_scope() as session:
            await session.execute(update(GmbReview).where(GmbReview.id == uuid.UUID(review_id)).values(**fields))
        await database.dispose()

    asyncio.run(_impl())


_MEDIA = [
    {"type": "IMAGE", "thumbnail_url": "https://lh3.googleusercontent.com/p/img1", "video_url": None, "label": "Dessert"},
    {
        "type": "VIDEO",
        "thumbnail_url": "https://lh3.googleusercontent.com/p/vid-thumb",
        "video_url": "https://video.googleusercontent.com/v/vid",
        "label": None,
    },
]


def test_review_response_without_media_has_empty_media_and_null_photo():
    owner_id = uuid.uuid4()
    location_id, review_id, account_id = _seed_location_with_review(owner_id)
    try:
        with TestClient(app) as client:
            listed = client.get(f"/api/v1/gmb/locations/{location_id}/reviews", headers=_auth_header(owner_id))
            single = client.get(f"/api/v1/gmb/reviews/{review_id}", headers=_auth_header(owner_id))
        for review in (listed.json()["data"][0], single.json()["data"]):
            assert review["media"] == []
            assert review["reviewer_profile_photo_url"] is None
    finally:
        _cleanup(account_id)


def test_review_response_exposes_media_and_photo_without_raw_google_fields():
    owner_id = uuid.uuid4()
    location_id, review_id, account_id = _seed_location_with_review(owner_id)
    try:
        _update_review(
            review_id,
            review_media_items=_MEDIA,
            reviewer_profile_photo_url="https://lh3.googleusercontent.com/a/photo",
            reviewer_anonymous=False,
        )
        with TestClient(app) as client:
            listed = client.get(f"/api/v1/gmb/locations/{location_id}/reviews", headers=_auth_header(owner_id))
            single = client.get(f"/api/v1/gmb/reviews/{review_id}", headers=_auth_header(owner_id))
        for resp in (listed, single):
            assert resp.status_code == 200, resp.text
            for raw_key in ("thumbnailUrl", "thumbnailLabel", "videoUrl", "reviewMediaItems", "google_review_resource"):
                assert raw_key not in resp.text
        for review in (listed.json()["data"][0], single.json()["data"]):
            assert review["reviewer_profile_photo_url"] == "https://lh3.googleusercontent.com/a/photo"
            assert review["media"] == _MEDIA
            assert [m["type"] for m in review["media"]] == ["IMAGE", "VIDEO"]
            assert set(review["media"][0]) == {"type", "thumbnail_url", "video_url", "label"}
            assert review["media"][0]["video_url"] is None  # nullable, present
    finally:
        _cleanup(account_id)


def test_anonymous_reviewer_photo_is_never_exposed_even_if_a_stale_row_holds_one():
    owner_id = uuid.uuid4()
    location_id, review_id, account_id = _seed_location_with_review(owner_id)
    try:
        _update_review(
            review_id,
            reviewer_profile_photo_url="https://lh3.googleusercontent.com/a/stale-photo",
            reviewer_anonymous=True,
        )
        with TestClient(app) as client:
            listed = client.get(f"/api/v1/gmb/locations/{location_id}/reviews", headers=_auth_header(owner_id))
            single = client.get(f"/api/v1/gmb/reviews/{review_id}", headers=_auth_header(owner_id))
        assert listed.json()["data"][0]["reviewer_profile_photo_url"] is None
        assert single.json()["data"]["reviewer_profile_photo_url"] is None
        assert "stale-photo" not in listed.text and "stale-photo" not in single.text
    finally:
        _cleanup(account_id)


def test_expired_review_api_does_not_expose_media():
    """An expired review whose row the retention sweep has not deleted yet
    must still 404 on get and vanish from the list (and its total) — its
    media must not be served in that gap."""
    from datetime import timedelta

    owner_id = uuid.uuid4()
    location_id, review_id, account_id = _seed_location_with_review(owner_id)
    try:
        _update_review(
            review_id,
            review_media_items=_MEDIA,
            content_retention_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )
        with TestClient(app) as client:
            listed = client.get(f"/api/v1/gmb/locations/{location_id}/reviews", headers=_auth_header(owner_id))
            single = client.get(f"/api/v1/gmb/reviews/{review_id}", headers=_auth_header(owner_id))
        assert single.status_code == 404
        assert listed.status_code == 200
        assert listed.json()["data"] == []
        assert listed.json()["metadata"]["total"] == 0
        assert "googleusercontent" not in single.text and "googleusercontent" not in listed.text
    finally:
        _cleanup(account_id)
