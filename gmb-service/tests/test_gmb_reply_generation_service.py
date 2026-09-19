"""Service-layer tests for `GmbReplyGenerationService` (AI-COMMON-3) — AI
reply generation for one Google review.

Run against the real migrated `gmb` schema via the rollback `db_session`
fixture, with an injected fake `GMBReviewReplyGenerator`. No HTTP. Real
Redis is used for the concurrency-lock tests (a fresh `RedisClient` per
test, never the app's shared singleton — mirrors review-service's own
`tests/_rc4_helpers.py` reasoning).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.enums import AutomationStatus, GmbReplyGenerationStatus
from app.models.gmb_reply_generation_attempt import GmbReplyGenerationAttempt
from app.models.gmb_review import GmbReview
from app.repositories.automation_settings_repository import AutomationSettingsRepository
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_reply_generation_attempt_repository import (
    GmbReplyGenerationAttemptRepository,
)
from app.repositories.gmb_review_repository import GmbReviewRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.ai.input import GMBReplyGenerationInput, GMBReplyGenerationResult
from app.services.gmb_reply_generation_service import GmbReplyGenerationService
from app.services.location_service import LocationService
from app.services.oauth_service import GmbOAuthService
from sendlo_ai import AIErrorKind, ProviderError
from sendlo_shared.exceptions import (
    ConflictException,
    ExternalServiceException,
    NotFoundException,
    RateLimitException,
)
from sendlo_shared.redis import RedisClient
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio


# ----------------------------------------------------------------------
# Fake generators
# ----------------------------------------------------------------------
class RecordingGenerator:
    """Succeeds; echoes the business name so a validation-passing reply is
    produced, and records the last input it was handed."""

    def __init__(self, *, provider="fake", model="fake-1"):
        self.calls = 0
        self.last_input: GMBReplyGenerationInput | None = None
        self._provider = provider
        self._model = model

    async def generate(self, inputs: GMBReplyGenerationInput) -> GMBReplyGenerationResult:
        self.calls += 1
        self.last_input = inputs
        text = f"Thank you so much for the kind words about {inputs.business_name}!"
        return GMBReplyGenerationResult(
            text=text[: inputs.max_chars], provider=self._provider, model=self._model,
            prompt_tokens=11, completion_tokens=22,
        )


class FixedTextGenerator:
    def __init__(self, text: str, *, provider="fake", model="fake-1"):
        self._text = text
        self._provider = provider
        self._model = model
        self.calls = 0

    async def generate(self, inputs: GMBReplyGenerationInput) -> GMBReplyGenerationResult:
        self.calls += 1
        return GMBReplyGenerationResult(
            text=self._text, provider=self._provider, model=self._model,
            prompt_tokens=1, completion_tokens=1,
        )


class RaisingGenerator:
    def __init__(self, exc: Exception):
        self._exc = exc
        self.calls = 0

    async def generate(self, inputs):  # noqa: ARG002
        self.calls += 1
        raise self._exc


class NotImplementedGenerator:
    async def generate(self, inputs):  # noqa: ARG002
        raise NotImplementedError("AI reply generation is not configured (GMB_REPLY_AI_PROVIDER=none).")


# ----------------------------------------------------------------------
# Seeding
# ----------------------------------------------------------------------
async def _enabled_location_with_review(db_session, user_id, *, star_rating=5, comment="Great!"):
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
        star_rating=star_rating,
        comment=comment,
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


def _make_service(db, *, generator, redis=None) -> GmbReplyGenerationService:
    # A FRESH RedisClient per service (never the app's shared singleton) —
    # mirrors review-service's tests/_rc4_helpers.py::make_service.
    return GmbReplyGenerationService(
        db=db,
        settings=get_settings(),
        redis_client=redis or RedisClient(get_settings().redis_url),
        location_repo=GmbLocationRepository(db),
        review_repo=GmbReviewRepository(db),
        context_repo=BusinessContextRepository(db),
        automation_repo=AutomationSettingsRepository(db),
        attempt_repo=GmbReplyGenerationAttemptRepository(db),
        generator=generator,
    )


async def _rows(db, gmb_review_id):
    return list(
        await db.scalars(
            select(GmbReplyGenerationAttempt)
            .where(GmbReplyGenerationAttempt.gmb_review_id == gmb_review_id)
            .order_by(GmbReplyGenerationAttempt.attempt)
        )
    )


# ----------------------------------------------------------------------
# 1-3: positive / negative / neutral generation
# ----------------------------------------------------------------------
@pytest.mark.parametrize("rating", [5, 1, 3])
async def test_generate_succeeds_across_ratings(db_session, rating):
    owner_id = uuid.uuid4()
    _location, review = await _enabled_location_with_review(db_session, owner_id, star_rating=rating)
    generator = RecordingGenerator()
    service = _make_service(db_session, generator=generator)

    outcome = await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)

    assert outcome["status"] == "ready"
    assert generator.calls == 1
    assert generator.last_input.star_rating == rating
    rows = await _rows(db_session, review.id)
    assert len(rows) == 1
    assert rows[0].status == GmbReplyGenerationStatus.SUCCEEDED
    assert rows[0].is_current is True


# ----------------------------------------------------------------------
# 4: business-context grounding
# ----------------------------------------------------------------------
async def test_business_context_grounds_the_input(db_session):
    owner_id = uuid.uuid4()
    location, review = await _enabled_location_with_review(db_session, owner_id)
    context_repo = BusinessContextRepository(db_session)
    await context_repo.upsert(
        gmb_location_id=location.id,
        admin_id=None,
        business_name="Skyra Unisex Salon",
        category="Hair Salon",
        brand_tone="warm",
        sign_off="- Team Skyra",
    )
    generator = RecordingGenerator()
    service = _make_service(db_session, generator=generator)

    await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)

    assert generator.last_input.business_name == "Skyra Unisex Salon"
    assert generator.last_input.category == "Hair Salon"
    assert generator.last_input.brand_tone == "warm"
    assert generator.last_input.sign_off == "- Team Skyra"


async def test_falls_back_to_location_display_name_without_context(db_session):
    owner_id = uuid.uuid4()
    location, review = await _enabled_location_with_review(db_session, owner_id)
    generator = RecordingGenerator()
    service = _make_service(db_session, generator=generator)

    await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)

    assert generator.last_input.business_name == location.display_name


# ----------------------------------------------------------------------
# 5-6: missing reviewer name / empty review text
# ----------------------------------------------------------------------
async def test_missing_reviewer_name_still_generates(db_session):
    owner_id = uuid.uuid4()
    _location, review = await _enabled_location_with_review(db_session, owner_id)
    review.reviewer_display_name = None
    await db_session.flush()
    generator = RecordingGenerator()
    service = _make_service(db_session, generator=generator)

    outcome = await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)

    assert outcome["status"] == "ready"
    assert generator.last_input.reviewer_display_name is None


async def test_rating_only_review_with_no_comment_still_generates(db_session):
    owner_id = uuid.uuid4()
    _location, review = await _enabled_location_with_review(db_session, owner_id, comment=None)
    generator = RecordingGenerator()
    service = _make_service(db_session, generator=generator)

    outcome = await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)

    assert outcome["status"] == "ready"
    assert generator.last_input.review_text is None


# ----------------------------------------------------------------------
# 7-8: malformed / excessive output rejection (via ProviderError from the
# router layer — the generator surfaces the router's already-normalised
# failure, exactly like a real RouterGMBReplyGenerator would)
# ----------------------------------------------------------------------
async def test_malformed_output_records_failed_row(db_session):
    owner_id = uuid.uuid4()
    _location, review = await _enabled_location_with_review(db_session, owner_id)
    generator = RaisingGenerator(ProviderError(AIErrorKind.MALFORMED_OUTPUT, provider="OPENAI"))
    service = _make_service(db_session, generator=generator)

    with pytest.raises(ExternalServiceException):
        await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)

    rows = await _rows(db_session, review.id)
    assert len(rows) == 1
    assert rows[0].status == GmbReplyGenerationStatus.FAILED
    assert rows[0].error_kind == "MALFORMED_OUTPUT"
    assert rows[0].is_current is False


async def test_excessive_output_records_failed_row(db_session):
    owner_id = uuid.uuid4()
    _location, review = await _enabled_location_with_review(db_session, owner_id)
    generator = RaisingGenerator(ProviderError(AIErrorKind.VALIDATION_ERROR, provider="OPENAI"))
    service = _make_service(db_session, generator=generator)

    with pytest.raises(ExternalServiceException):
        await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)

    rows = await _rows(db_session, review.id)
    assert rows[0].status == GmbReplyGenerationStatus.FAILED
    assert rows[0].error_kind == "VALIDATION_ERROR"


# ----------------------------------------------------------------------
# 9: provider failure propagation through the common AI layer
# ----------------------------------------------------------------------
async def test_provider_timeout_records_failed_row(db_session):
    owner_id = uuid.uuid4()
    _location, review = await _enabled_location_with_review(db_session, owner_id)
    generator = RaisingGenerator(TimeoutError())
    service = _make_service(db_session, generator=generator)

    with pytest.raises(ExternalServiceException):
        await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)

    rows = await _rows(db_session, review.id)
    assert rows[0].status == GmbReplyGenerationStatus.FAILED
    assert rows[0].error_kind == "TIMEOUT"


async def test_no_provider_configured_persists_nothing(db_session):
    owner_id = uuid.uuid4()
    _location, review = await _enabled_location_with_review(db_session, owner_id)
    generator = RaisingGenerator(ProviderError(AIErrorKind.NO_PROVIDER))
    service = _make_service(db_session, generator=generator)

    with pytest.raises(ExternalServiceException):
        await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)

    rows = await _rows(db_session, review.id)
    assert rows == []


async def test_unconfigured_provider_persists_nothing(db_session):
    owner_id = uuid.uuid4()
    _location, review = await _enabled_location_with_review(db_session, owner_id)
    service = _make_service(db_session, generator=NotImplementedGenerator())

    with pytest.raises(ExternalServiceException):
        await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)

    rows = await _rows(db_session, review.id)
    assert rows == []


# ----------------------------------------------------------------------
# 10: no fabricated unsupported business facts (validated at the
# reply_validation layer — see test_gmb_reply_validation.py — this proves
# the failure surfaces correctly end-to-end through the service too)
# ----------------------------------------------------------------------
async def test_unsupported_offer_output_rejected_end_to_end(db_session):
    owner_id = uuid.uuid4()
    _location, review = await _enabled_location_with_review(db_session, owner_id)
    generator = RaisingGenerator(ProviderError(AIErrorKind.VALIDATION_ERROR, provider="OPENAI"))
    service = _make_service(db_session, generator=generator)

    with pytest.raises(ExternalServiceException):
        await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)


# ----------------------------------------------------------------------
# Automation kill-switch
# ----------------------------------------------------------------------
async def test_disabled_automation_blocks_generation(db_session):
    owner_id = uuid.uuid4()
    location, review = await _enabled_location_with_review(db_session, owner_id)
    await AutomationSettingsRepository(db_session).update(
        location.id, status=AutomationStatus.AUTOMATION_DISABLED,
        auto_reply_min_rating=3, auto_reply_max_rating=5,
    )
    service = _make_service(db_session, generator=RecordingGenerator())

    with pytest.raises(ConflictException):
        await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)


# ----------------------------------------------------------------------
# Idempotency / regenerate / caps
# ----------------------------------------------------------------------
async def test_generate_is_idempotent_without_regenerate(db_session):
    owner_id = uuid.uuid4()
    _location, review = await _enabled_location_with_review(db_session, owner_id)
    generator = RecordingGenerator()
    service = _make_service(db_session, generator=generator)

    first = await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)
    second = await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)

    assert generator.calls == 1
    assert first["reply"]["attempt"] == second["reply"]["attempt"] == 1


async def test_regenerate_creates_new_row_and_moves_is_current(db_session):
    owner_id = uuid.uuid4()
    _location, review = await _enabled_location_with_review(db_session, owner_id)
    generator = RecordingGenerator()
    service = _make_service(db_session, generator=generator)

    await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)
    second = await service.generate(user_id=owner_id, review_id=review.id, regenerate=True)

    assert generator.calls == 2
    assert second["reply"]["attempt"] == 2
    rows = await _rows(db_session, review.id)
    assert len(rows) == 2
    assert rows[0].is_current is False
    assert rows[1].is_current is True


async def test_attempt_cap_blocks_further_generation(db_session):
    owner_id = uuid.uuid4()
    _location, review = await _enabled_location_with_review(db_session, owner_id)
    generator = RaisingGenerator(ProviderError(AIErrorKind.SERVER_ERROR, provider="OPENAI"))
    service = _make_service(db_session, generator=generator)
    service._settings = service._settings.model_copy(update={"gmb_reply_ai_max_attempts_per_review": 2})

    for _ in range(2):
        with pytest.raises(ExternalServiceException):
            await service.generate(user_id=owner_id, review_id=review.id, regenerate=True)

    with pytest.raises(RateLimitException):
        await service.generate(user_id=owner_id, review_id=review.id, regenerate=True)


async def test_lock_held_returns_conflict(db_session):
    owner_id = uuid.uuid4()
    _location, review = await _enabled_location_with_review(db_session, owner_id)
    redis = RedisClient(get_settings().redis_url)
    lock_key = f"gmb-reply-gen:{review.id}"
    acquired = await redis.acquire_idempotency_lock(lock_key, ttl_seconds=30)
    assert acquired is True
    try:
        service = _make_service(db_session, generator=RecordingGenerator(), redis=redis)
        with pytest.raises(ConflictException):
            await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)
    finally:
        await redis.release_idempotency_lock(lock_key)


# ----------------------------------------------------------------------
# Ownership / status
# ----------------------------------------------------------------------
async def test_other_user_cannot_generate_for_someone_elses_review(db_session):
    owner_id = uuid.uuid4()
    _location, review = await _enabled_location_with_review(db_session, owner_id)
    service = _make_service(db_session, generator=RecordingGenerator())

    with pytest.raises(NotFoundException):
        await service.generate(user_id=uuid.uuid4(), review_id=review.id, regenerate=False)


async def test_get_status_progression(db_session):
    owner_id = uuid.uuid4()
    _location, review = await _enabled_location_with_review(db_session, owner_id)
    service = _make_service(db_session, generator=RecordingGenerator())

    none_status = await service.get_status(user_id=owner_id, review_id=review.id)
    assert none_status["status"] == "none"

    await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)
    ready_status = await service.get_status(user_id=owner_id, review_id=review.id)
    assert ready_status["status"] == "ready"


# ----------------------------------------------------------------------
# Content-retention compliance: cascade delete
# ----------------------------------------------------------------------
async def test_deleting_the_review_cascades_to_reply_attempts(db_session):
    owner_id = uuid.uuid4()
    _location, review = await _enabled_location_with_review(db_session, owner_id)
    service = _make_service(db_session, generator=RecordingGenerator())
    await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)
    assert len(await _rows(db_session, review.id)) == 1

    await db_session.delete(await db_session.get(GmbReview, review.id))
    await db_session.flush()

    remaining = await db_session.scalars(
        select(GmbReplyGenerationAttempt).where(GmbReplyGenerationAttempt.gmb_review_id == review.id)
    )
    assert list(remaining) == []
