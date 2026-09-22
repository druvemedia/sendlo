"""GMB-9H Gap #3 — `hold_reason` exposure on `GmbReplyResponse`.

Service-layer tests run against the real (migrated) `gmb` schema via the
rollback `db_session` fixture, mirroring `test_gmb_reply_generation_service
.py`'s own seeding helper. `hold_reason`'s COMPUTATION (which value gets
persisted, in which scenario, on which attempt) is already exhaustively
covered by `test_gmb_reply_automation.py`; these tests exist purely to
prove the field's END-TO-END EXPOSURE through `GmbReplyGenerationService
.get_status` -> `GmbReplyStatusResponse`/`GmbReplyResponse` -> the HTTP
JSON body of `GET /gmb/reviews/{id}/reply` — the thing that was actually
missing before GMB-9H. Attempt rows are constructed directly via the
repository (not by running the full automation worker) to keep these
tests focused on exposure, not re-deriving generation/publish logic.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.models.enums import (
    GmbReplyGenerationStatus,
    GmbReplyOrigin,
    GmbReplyWorkflowStatus,
)
from app.repositories.automation_settings_repository import AutomationSettingsRepository
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_reply_generation_attempt_repository import (
    GmbReplyGenerationAttemptRepository,
)
from app.repositories.gmb_review_repository import GmbReviewRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.repositories.reply_automation_consent_repository import GmbReplyAutomationConsentRepository
from app.schemas.reply import GmbReplyStatusResponse
from app.services.gmb_reply_generation_service import GmbReplyGenerationService
from app.services.location_service import LocationService
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.redis import RedisClient
from sendlo_shared.security import create_access_token
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio


async def _enabled_location_with_review(db_session, user_id):
    client = FakeGoogleBusinessProfileClient()
    settings = get_settings()
    oauth_service = GmbOAuthService(
        settings=settings,
        oauth_state_repo=OAuthStateRepository(db_session),
        gmb_account_repo=GmbAccountRepository(db_session),
        google_client=client,
    )
    url = await oauth_service.create_connect_request(user_id=user_id)
    state = url.split("state=")[1]
    account = await oauth_service.handle_callback(code="auth-code", state=state)

    location_service = LocationService(
        settings=settings,
        gmb_account_repo=GmbAccountRepository(db_session),
        gmb_location_repo=GmbLocationRepository(db_session),
        google_client=client,
        oauth_service=oauth_service,
    )
    locations = await location_service.discover_locations(user_id=user_id, account_id=account.id)
    location = await location_service.enable_location(user_id=user_id, location_id=locations[0].id)

    review_repo = GmbReviewRepository(db_session)
    now = datetime.now(timezone.utc)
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
    return location, review


def _make_service(db) -> GmbReplyGenerationService:
    client = FakeGoogleBusinessProfileClient()
    oauth_service = GmbOAuthService(
        settings=get_settings(),
        oauth_state_repo=OAuthStateRepository(db),
        gmb_account_repo=GmbAccountRepository(db),
        google_client=client,
    )
    return GmbReplyGenerationService(
        db=db,
        settings=get_settings(),
        redis_client=RedisClient(get_settings().redis_url),
        location_repo=GmbLocationRepository(db),
        review_repo=GmbReviewRepository(db),
        context_repo=BusinessContextRepository(db),
        automation_repo=AutomationSettingsRepository(db),
        attempt_repo=GmbReplyGenerationAttemptRepository(db),
        account_repo=GmbAccountRepository(db),
        oauth_service=oauth_service,
        google_client=client,
        generator=None,  # never invoked by get_status
        consent_repo=GmbReplyAutomationConsentRepository(db),
    )


async def _seed_current_attempt(db_session, review, location, *, hold_reason, origin=GmbReplyOrigin.AUTOMATION.value,
                                 workflow_status=GmbReplyWorkflowStatus.GENERATED.value):
    attempt_repo = GmbReplyGenerationAttemptRepository(db_session)
    row = await attempt_repo.create(
        gmb_review_id=review.id,
        gmb_location_id=location.id,
        attempt=1,
        status=GmbReplyGenerationStatus.SUCCEEDED,
        workflow_status=workflow_status,
        origin=origin,
        generated_text="Thank you for your review!",
        generated_text_char_count=27,
        provider="fake",
        model="fake-1",
        succeeded_at=datetime.now(timezone.utc),
        hold_reason=hold_reason,
    )
    await attempt_repo.set_current(review.id, row)
    await db_session.commit()
    return row


# ----------------------------------------------------------------------
# `get_status` -> outcome dict -> `GmbReplyStatusResponse` round trip
# ----------------------------------------------------------------------
async def test_null_hold_reason_for_an_ordinary_owner_reply(db_session):
    owner_id = uuid.uuid4()
    location, review = await _enabled_location_with_review(db_session, owner_id)
    await _seed_current_attempt(
        db_session, review, location, hold_reason=None, origin=GmbReplyOrigin.OWNER.value
    )
    service = _make_service(db_session)

    outcome = await service.get_status(user_id=owner_id, review_id=review.id)
    response = GmbReplyStatusResponse.model_validate(outcome)

    assert response.reply.hold_reason is None


@pytest.mark.parametrize("reason", ["VALIDATION_FAILED", "PUBLISH_FAILED", "GOOGLE_REPLY_EXISTS"])
async def test_persisted_hold_reason_is_exposed_via_get_status(db_session, reason):
    """These three are exactly the `hold_reason` values that can appear on
    a `SUCCEEDED` (i.e. "ready", reply-bearing) attempt — see
    `GmbReplyGenerationService._outcome`'s own status mapping and this
    file's module docstring. `GENERATION_FAILED`/`CONSENT_*`/etc. are
    written only onto `FAILED` rows or are pre-generation/ephemeral (never
    reach a `SUCCEEDED` row at all), so `_outcome` never surfaces them
    inside a `reply` object — see Gap #3's own "IMPORTANT NUANCE" in
    `app/schemas/reply.py`'s module docstring."""
    owner_id = uuid.uuid4()
    location, review = await _enabled_location_with_review(db_session, owner_id)
    await _seed_current_attempt(db_session, review, location, hold_reason=reason)
    service = _make_service(db_session)

    outcome = await service.get_status(user_id=owner_id, review_id=review.id)
    response = GmbReplyStatusResponse.model_validate(outcome)

    assert response.status == "ready"
    assert response.reply is not None
    assert response.reply.hold_reason == reason


async def test_hold_reason_is_null_for_a_successfully_published_automation_reply(db_session):
    owner_id = uuid.uuid4()
    location, review = await _enabled_location_with_review(db_session, owner_id)
    await _seed_current_attempt(
        db_session, review, location, hold_reason=None, workflow_status=GmbReplyWorkflowStatus.PUBLISHED.value
    )
    service = _make_service(db_session)

    outcome = await service.get_status(user_id=owner_id, review_id=review.id)
    response = GmbReplyStatusResponse.model_validate(outcome)

    assert response.reply.workflow_status == "PUBLISHED"
    assert response.reply.hold_reason is None


async def test_hold_reason_serializes_to_json_with_the_rest_of_the_reply(db_session):
    """Belt-and-suspenders: prove the field survives `model_dump(mode="json")`
    — the exact call `app/api/v1/reply.py` makes on every route — not just
    `model_validate`."""
    owner_id = uuid.uuid4()
    location, review = await _enabled_location_with_review(db_session, owner_id)
    await _seed_current_attempt(db_session, review, location, hold_reason="PUBLISH_FAILED")
    service = _make_service(db_session)

    outcome = await service.get_status(user_id=owner_id, review_id=review.id)
    body = GmbReplyStatusResponse.model_validate(outcome).model_dump(mode="json")

    assert body["reply"]["hold_reason"] == "PUBLISH_FAILED"


# ----------------------------------------------------------------------
# HTTP-level: `GET /gmb/reviews/{id}/reply`
# ----------------------------------------------------------------------
_FAR_FUTURE = datetime(2099, 1, 1, tzinfo=timezone.utc)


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


def _seed_review_with_current_attempt_over_real_commit(owner_id: uuid.UUID, *, hold_reason, origin) -> uuid.UUID:
    """Mirrors `test_gmb_reply_api.py::_seed_enabled_location_with_review`'s
    real-commit-via-`asyncio.run` posture — needed here because the HTTP
    round trip below opens its own `TestClient`/event loop and can't see
    the rollback-scoped `db_session` fixture's uncommitted transaction."""
    import asyncio

    from app.db.session import database

    async def _impl() -> uuid.UUID:
        async with database.session_scope() as session:
            location, review = await _enabled_location_with_review(session, owner_id)
            # Same reasoning as `test_gmb_reply_api.py`: keep the review-
            # sync worker's own "everything due" tests from ever picking
            # up this real, cross-test-file-persisted location.
            location.next_review_sync_at = _FAR_FUTURE
            await session.flush()
            await _seed_current_attempt(session, review, location, hold_reason=hold_reason, origin=origin)
            return review.id

    review_id = asyncio.run(_impl())
    asyncio.run(database.dispose())
    return review_id


def test_get_reply_over_http_exposes_a_persisted_hold_reason():
    from app.main import app

    owner_id = uuid.uuid4()
    review_id = _seed_review_with_current_attempt_over_real_commit(
        owner_id, hold_reason="GOOGLE_REPLY_EXISTS", origin=GmbReplyOrigin.AUTOMATION.value
    )

    with TestClient(app) as client:
        resp = client.get(f"/api/v1/gmb/reviews/{review_id}/reply", headers=_auth_header(owner_id))

    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["reply"]["hold_reason"] == "GOOGLE_REPLY_EXISTS"


def test_get_reply_over_http_exposes_a_null_hold_reason_for_an_owner_reply():
    from app.main import app

    owner_id = uuid.uuid4()
    review_id = _seed_review_with_current_attempt_over_real_commit(
        owner_id, hold_reason=None, origin=GmbReplyOrigin.OWNER.value
    )

    with TestClient(app) as client:
        resp = client.get(f"/api/v1/gmb/reviews/{review_id}/reply", headers=_auth_header(owner_id))

    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["reply"]["hold_reason"] is None
