"""GMB-9F: unattended (automatic) Google review-reply generation,
validation, approval and publishing —
`GmbReplyGenerationService.automate_review`, the ONLY code path that may
create an `origin=AUTOMATION` attempt or set
`approved_by=AUTOMATION_RULE`.

Run against the real migrated `gmb` schema via the rollback `db_session`
fixture, with `FakeGoogleBusinessProfileClient` standing in for Google and
real Redis for the fail-closed-lock tests (a fresh `RedisClient` per test,
never the app's shared singleton — same convention as every other
service-level GMB reply test file). Never calls `generate`/`edit`/
`approve`/`publish` (the owner-triggered HTTP-facing methods) — every
scenario here drives `automate_review` directly, exactly as
`app/workers/reply_automation_worker.py` does.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import get_settings
from app.models.enums import GmbReplyGenerationStatus, GmbReplyOrigin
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
from app.repositories.reply_automation_consent_repository import GmbReplyAutomationConsentRepository
from app.schemas.automation_consent import CONSENT_TEXT_VERSION
from app.services.ai.input import GMBReplyGenerationResult
from app.services.business_context_service import BusinessContextService
from app.services.gmb_reply_generation_service import GmbReplyGenerationService
from app.services.google_client import GooglePermissionDeniedError
from app.services.location_service import LocationService
from app.services.oauth_service import GmbOAuthService
from app.services.reply_automation_consent_service import GmbReplyConsentService
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.redis import RedisClient
from sendlo_shared.utils import utcnow
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio

_DEFAULT_TEXT = "Thank you so much, we're thrilled you enjoyed your visit!"


# ----------------------------------------------------------------------
# Generators
# ----------------------------------------------------------------------
class _ControllableGenerator:
    def __init__(self, text: str = _DEFAULT_TEXT) -> None:
        self.text = text
        self.calls = 0

    async def generate(self, inputs):  # noqa: ARG002
        self.calls += 1
        return GMBReplyGenerationResult(
            text=self.text, provider="fake", model="fake-1", prompt_tokens=1, completion_tokens=1
        )


class _RaisingGenerator:
    async def generate(self, inputs):  # noqa: ARG002
        raise RuntimeError("provider exploded")


class _OwnerClaimsMidGenerationGenerator:
    """Simulates the owner-edit race: WHILE the (slow) AI call is in
    flight, the owner independently creates and makes current a brand-new
    OWNER-origin attempt for the SAME review — representing a real
    `generate(regenerate=True)` call that happened to slip past the lock
    during a narrow Redis-outage window. Automation must abandon its own
    attempt outright, never demote the owner's row."""

    def __init__(self, db, review_id: uuid.UUID, location_id: uuid.UUID, text: str = _DEFAULT_TEXT) -> None:
        self.db = db
        self.review_id = review_id
        self.location_id = location_id
        self.text = text

    async def generate(self, inputs):  # noqa: ARG002
        attempts = GmbReplyGenerationAttemptRepository(self.db)
        row = await attempts.create(
            gmb_review_id=self.review_id,
            gmb_location_id=self.location_id,
            attempt=await attempts.next_attempt(self.review_id),
            status=GmbReplyGenerationStatus.SUCCEEDED,
            workflow_status="GENERATED",
            origin="OWNER",
            generated_text="The owner's own independent reply.",
            generated_text_char_count=34,
            succeeded_at=utcnow(),
        )
        await attempts.set_current(self.review_id, row)
        return GMBReplyGenerationResult(
            text=self.text, provider="fake", model="fake-1", prompt_tokens=1, completion_tokens=1
        )


class _RevokeConsentMidGenerationGenerator:
    """Simulates the consent-revocation race: consent is revoked WHILE the
    AI call is in flight — automate_review must still reach `APPROVED`
    internally (no separate approve gate exists) but the FINAL pre-publish
    recheck must catch the revocation and issue ZERO Google writes."""

    def __init__(self, db, owner_id: uuid.UUID, location_id: uuid.UUID, text: str = _DEFAULT_TEXT) -> None:
        self.db = db
        self.owner_id = owner_id
        self.location_id = location_id
        self.text = text

    async def generate(self, inputs):  # noqa: ARG002
        consent_service = GmbReplyConsentService(
            location_repo=GmbLocationRepository(self.db),
            settings_repo=AutomationSettingsRepository(self.db),
            consent_repo=GmbReplyAutomationConsentRepository(self.db),
        )
        await consent_service.revoke(user_id=self.owner_id, location_id=self.location_id)
        return GMBReplyGenerationResult(
            text=self.text, provider="fake", model="fake-1", prompt_tokens=1, completion_tokens=1
        )


class _ChangeRatingMidGenerationGenerator:
    """Simulates the rating-change race: the review's star rating changes
    (Google re-sync overwrote it) WHILE the AI call is in flight."""

    def __init__(self, db, review_id: uuid.UUID, new_rating: int, text: str = _DEFAULT_TEXT) -> None:
        self.db = db
        self.review_id = review_id
        self.new_rating = new_rating
        self.text = text

    async def generate(self, inputs):  # noqa: ARG002
        review = await self.db.get(GmbReview, self.review_id)
        review.star_rating = self.new_rating
        await self.db.flush()
        return GMBReplyGenerationResult(
            text=self.text, provider="fake", model="fake-1", prompt_tokens=1, completion_tokens=1
        )


class _ChangeReviewContentMidGenerationGenerator:
    """Simulates the review-content-change race: the review's
    `google_update_time` (and comment) changes — a real Google re-sync
    landed — WHILE the AI call is in flight."""

    def __init__(self, db, review_id: uuid.UUID, text: str = _DEFAULT_TEXT) -> None:
        self.db = db
        self.review_id = review_id
        self.text = text

    async def generate(self, inputs):  # noqa: ARG002
        review = await self.db.get(GmbReview, self.review_id)
        review.google_update_time = utcnow()
        review.comment = "Actually, edited my review completely."
        await self.db.flush()
        return GMBReplyGenerationResult(
            text=self.text, provider="fake", model="fake-1", prompt_tokens=1, completion_tokens=1
        )


# ----------------------------------------------------------------------
# Seeding helpers
# ----------------------------------------------------------------------
def _make_service(db, *, client: FakeGoogleBusinessProfileClient, generator=None, redis=None) -> GmbReplyGenerationService:
    oauth_service = GmbOAuthService(
        settings=get_settings(),
        oauth_state_repo=OAuthStateRepository(db),
        gmb_account_repo=GmbAccountRepository(db),
        google_client=client,
    )
    return GmbReplyGenerationService(
        db=db,
        settings=get_settings(),
        redis_client=redis or RedisClient(get_settings().redis_url),
        location_repo=GmbLocationRepository(db),
        review_repo=GmbReviewRepository(db),
        context_repo=BusinessContextRepository(db),
        automation_repo=AutomationSettingsRepository(db),
        attempt_repo=GmbReplyGenerationAttemptRepository(db),
        account_repo=GmbAccountRepository(db),
        oauth_service=oauth_service,
        google_client=client,
        generator=generator or _ControllableGenerator(),
        consent_repo=GmbReplyAutomationConsentRepository(db),
    )


async def _enabled_location(db_session, owner_id, *, client: FakeGoogleBusinessProfileClient):
    oauth_service = GmbOAuthService(
        settings=get_settings(),
        oauth_state_repo=OAuthStateRepository(db_session),
        gmb_account_repo=GmbAccountRepository(db_session),
        google_client=client,
    )
    url = await oauth_service.create_connect_request(user_id=owner_id)
    state = url.split("state=")[1]
    account = await oauth_service.handle_callback(code="auth-code", state=state)

    location_service = LocationService(
        settings=get_settings(),
        gmb_account_repo=GmbAccountRepository(db_session),
        gmb_location_repo=GmbLocationRepository(db_session),
        google_client=client,
        oauth_service=oauth_service,
    )
    locations = await location_service.discover_locations(user_id=owner_id, account_id=account.id)
    return await location_service.enable_location(user_id=owner_id, location_id=locations[0].id)


async def _grant_consent(db_session, owner_id, location_id):
    service = GmbReplyConsentService(
        location_repo=GmbLocationRepository(db_session),
        settings_repo=AutomationSettingsRepository(db_session),
        consent_repo=GmbReplyAutomationConsentRepository(db_session),
    )
    return await service.grant(user_id=owner_id, location_id=location_id, consent_text_version=CONSENT_TEXT_VERSION)


async def _consented_location(db_session, owner_id, *, client: FakeGoogleBusinessProfileClient):
    location = await _enabled_location(db_session, owner_id, client=client)
    await _grant_consent(db_session, owner_id, location.id)
    return location


async def _seed_review(
    db_session,
    location,
    *,
    google_review_id: str = "rev-1",
    star_rating: int | None = 5,
    comment: str | None = "Absolutely wonderful staff and great food, we'll be back soon!",
    google_create_time: datetime | None = None,
    google_update_time: datetime | None = None,
    content_retention_expires_at: datetime | None = None,
    # GMB-9K: `None` (the default, matching every existing caller's
    # behavior byte-for-byte) means "no Google reply yet" — the ordinary
    # case every other test in this file relies on. Pass an actual string
    # to seed a review that already has a SYNCED Google reply, for the
    # new skip-eligibility tests below.
    google_reply_comment: str | None = None,
):
    now = datetime.now(timezone.utc)
    review, _, _ = await GmbReviewRepository(db_session).upsert_from_google(
        gmb_location_id=location.id,
        google_review_id=google_review_id,
        google_review_resource=f"{location.google_location_resource}/reviews/{google_review_id}",
        reviewer_display_name="Priya S.",
        reviewer_profile_photo_url=None,
        reviewer_anonymous=False,
        star_rating=star_rating,
        comment=comment,
        google_create_time=google_create_time or now,
        google_update_time=google_update_time or now,
        google_reply_comment=google_reply_comment,
        google_reply_update_time=None,
        google_reply_state=None,
        google_policy_violation=None,
        google_review_reply_url=None,
        last_synced_at=now,
        content_retention_expires_at=content_retention_expires_at or (now + timedelta(days=30)),
    )
    return review


async def _current(db_session, review_id):
    return await GmbReplyGenerationAttemptRepository(db_session).get_current(review_id)


async def _happy_path(db_session, owner_id, *, star_rating=5, comment="Loved every minute of our stay here!", client=None):
    client = client or FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location, star_rating=star_rating, comment=comment)
    service = _make_service(db_session, client=client)
    return service, location, review, client


# ----------------------------------------------------------------------
# A. Consent / eligibility gating (pre-generation)
# ----------------------------------------------------------------------
async def test_no_consent_at_all_is_held_and_creates_no_attempt(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)  # no consent granted
    review = await _seed_review(db_session, location)
    service = _make_service(db_session, client=client)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result == {"status": "held", "hold_reason": "CONSENT_NOT_EFFECTIVE", "review_id": str(review.id)}
    assert await _current(db_session, review.id) is None
    assert client.update_review_reply_calls == 0


async def test_reply_mode_not_auto_4_5_is_held_consent_not_effective(db_session):
    """A location can never reach `reply_mode == AUTO_4_5` without going
    through `GmbReplyConsentService.grant` (see that enum's own docstring)
    — the product default (`APPROVAL_REQUIRED`) alone must hold."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    service = _make_service(db_session, client=client)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "CONSENT_NOT_EFFECTIVE"


async def test_revoked_consent_is_held_consent_revoked(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    consent_service = GmbReplyConsentService(
        location_repo=GmbLocationRepository(db_session),
        settings_repo=AutomationSettingsRepository(db_session),
        consent_repo=GmbReplyAutomationConsentRepository(db_session),
    )
    await consent_service.revoke(user_id=owner_id, location_id=location.id)
    service = _make_service(db_session, client=client)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    # reply_mode is flipped back to APPROVAL_REQUIRED on revoke — this
    # is caught by the reply_mode check first.
    assert result["hold_reason"] == "CONSENT_NOT_EFFECTIVE"


async def test_future_effective_from_consent_is_held(db_session):
    from app.models.reply_automation_consent import GmbReplyAutomationConsent

    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    now = datetime.now(timezone.utc)
    db_session.add(
        GmbReplyAutomationConsent(
            gmb_location_id=location.id,
            granted_by_user_id=owner_id,
            mode="AUTO_4_5",
            min_rating=4,
            consent_text_version=CONSENT_TEXT_VERSION,
            effective_from=now + timedelta(days=1),
            granted_at=now,
        )
    )
    await AutomationSettingsRepository(db_session).set_reply_mode(location.id, "AUTO_4_5")
    await db_session.flush()
    generator = _ControllableGenerator()
    service = _make_service(db_session, client=client, generator=generator)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "CONSENT_REVOKED"
    # Caught by the PRE-generation gate specifically — never even reaches
    # the AI generator, and no attempt row is created at all (contrast
    # the FINAL pre-publish recheck's OWN, separate consent re-check,
    # which holds an ALREADY-generated/approved row instead — see
    # `test_consent_revoked_mid_generation_yields_zero_writes`).
    assert generator.calls == 0
    assert await _current(db_session, review.id) is None


async def test_disabled_location_is_held_location_unavailable(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    await GmbLocationRepository(db_session).set_enabled(location, enabled=False)
    service = _make_service(db_session, client=client)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "LOCATION_UNAVAILABLE"


async def test_disconnected_account_is_held_location_unavailable(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    account = await GmbAccountRepository(db_session).get_by_id(location.gmb_account_id)
    await GmbAccountRepository(db_session).disconnect(account)
    service = _make_service(db_session, client=client)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "LOCATION_UNAVAILABLE"


async def test_expired_location_content_is_held_location_unavailable(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    location.google_content_expires_at = utcnow() - timedelta(days=1)
    await db_session.flush()
    service = _make_service(db_session, client=client)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "LOCATION_UNAVAILABLE"
    assert client.update_review_reply_calls == 0


async def test_missing_review_is_held_review_expired(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    service = _make_service(db_session, client=client)

    result = await service.automate_review(review_id=uuid.uuid4(), location_id=location.id)

    assert result["hold_reason"] == "REVIEW_EXPIRED"


async def test_missing_location_is_held_location_unavailable(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    service = _make_service(db_session, client=client)

    result = await service.automate_review(review_id=review.id, location_id=uuid.uuid4())

    assert result["hold_reason"] == "LOCATION_UNAVAILABLE"


async def test_review_past_content_retention_is_held_review_expired(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(
        db_session, location, content_retention_expires_at=utcnow() - timedelta(days=1)
    )
    service = _make_service(db_session, client=client)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "REVIEW_EXPIRED"


# ----------------------------------------------------------------------
# B. Rating eligibility — EXACTLY star_rating IN (4, 5)
# ----------------------------------------------------------------------
@pytest.mark.parametrize("rating", [5, 4])
async def test_eligible_ratings_are_automated_end_to_end(db_session, rating):
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), star_rating=rating)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["reply"]["workflow_status"] == "PUBLISHED"
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "PUBLISHED"
    assert attempt.origin == "AUTOMATION"
    assert attempt.approved_by == "AUTOMATION_RULE"
    assert client.update_review_reply_calls == 1


async def test_unrated_review_is_never_automated(db_session):
    """An unrated review is the one rating value that is NEVER eligible
    for either automation path (contrast 1-3★, now suggestion-eligible
    per GMB-9F FIX-1 below)."""
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), star_rating=None)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "RATING_CHANGED"
    assert await _current(db_session, review.id) is None
    assert client.update_review_reply_calls == 0


# ----------------------------------------------------------------------
# B2. GMB-9F FIX-1: 1-3★ automation — generate a SUGGESTION only, never
# approved, never published. Locked product behavior:
#   1-3★  -> automatically generate a suggestion for OWNER review
#   4-5★  -> generate -> validate -> auto-approve -> publish (UNCHANGED)
# ----------------------------------------------------------------------
@pytest.mark.parametrize("rating", [1, 2, 3])
async def test_1_to_3_star_automation_generates_a_suggestion_but_never_publishes(db_session, rating):
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), star_rating=rating)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["status"] == "suggested"
    attempt = await _current(db_session, review.id)
    assert attempt is not None
    assert attempt.generated_text  # a real suggestion was produced
    assert attempt.workflow_status == "GENERATED"  # never advances past a draft
    assert attempt.workflow_status not in ("APPROVED", "PUBLISHED")
    assert client.update_review_reply_calls == 0  # NEVER calls Google updateReply


@pytest.mark.parametrize("rating", [1, 2, 3])
async def test_1_to_3_star_suggestion_has_automation_origin(db_session, rating):
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), star_rating=rating)

    await service.automate_review(review_id=review.id, location_id=location.id)

    attempt = await _current(db_session, review.id)
    assert attempt.origin == "AUTOMATION"


@pytest.mark.parametrize("rating", [1, 2, 3])
async def test_1_to_3_star_suggestion_is_never_approved_by_automation_rule(db_session, rating):
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), star_rating=rating)

    await service.automate_review(review_id=review.id, location_id=location.id)

    attempt = await _current(db_session, review.id)
    assert attempt.approved_by != "AUTOMATION_RULE"
    assert attempt.approved_by is None  # never approved at all — by anyone
    assert attempt.approved_text is None
    assert attempt.approved_at is None


@pytest.mark.parametrize("rating", [1, 2, 3])
async def test_1_to_3_star_suggestion_never_calls_google_update_reply(db_session, rating):
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), star_rating=rating)

    await service.automate_review(review_id=review.id, location_id=location.id)

    assert client.update_review_reply_calls == 0
    assert client.get_review_calls == 0  # never even reads Google's current reply — no publish attempt at all


async def test_1_to_3_star_suggestion_respects_consent(db_session):
    """No consent granted at all — a 1-3★ review must be held exactly
    like a 4-5★ one, never generated unattended without consent."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)  # no consent
    review = await _seed_review(db_session, location, star_rating=2)
    service = _make_service(db_session, client=client)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "CONSENT_NOT_EFFECTIVE"
    assert await _current(db_session, review.id) is None


async def test_1_to_3_star_suggestion_respects_revoked_consent(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location, star_rating=1)
    consent_service = GmbReplyConsentService(
        location_repo=GmbLocationRepository(db_session),
        settings_repo=AutomationSettingsRepository(db_session),
        consent_repo=GmbReplyAutomationConsentRepository(db_session),
    )
    await consent_service.revoke(user_id=owner_id, location_id=location.id)
    service = _make_service(db_session, client=client)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "CONSENT_NOT_EFFECTIVE"


async def test_1_to_3_star_suggestion_respects_retention_expiry(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(
        db_session, location, star_rating=3, content_retention_expires_at=utcnow() - timedelta(days=1)
    )
    service = _make_service(db_session, client=client)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "REVIEW_EXPIRED"
    assert await _current(db_session, review.id) is None


async def test_1_to_3_star_suggestion_respects_attempt_cap(db_session):
    """A 1-3★ suggestion that keeps failing generation exhausts the SAME
    automation attempt cap the 4-5★ path uses — never unbounded retries."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location, star_rating=2)
    max_attempts = get_settings().gmb_reply_automation_max_attempts_per_review

    last_result = None
    for _ in range(max_attempts + 1):
        service = _make_service(db_session, client=client, generator=_RaisingGenerator())
        last_result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert last_result["hold_reason"] == "MAX_ATTEMPTS_EXCEEDED"
    count = await GmbReplyGenerationAttemptRepository(db_session).count_for_review_by_origin(
        review.id, "AUTOMATION"
    )
    assert count == max_attempts


async def test_1_to_3_star_suggestion_still_passes_the_normal_validator(db_session):
    """An ungrounded URL fails the STANDARD validator too (not just the
    stricter automation-only one) — a 1-3★ suggestion that fails it is
    held with VALIDATION_FAILED, same as the 4-5★ path's own validation
    failure handling, but still never touches Google either way."""
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), star_rating=2)
    unsafe_service = _make_service(
        db_session, client=client, generator=_ControllableGenerator(text="Sorry to hear that! Visit https://totally-made-up.example.com")
    )

    result = await unsafe_service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "VALIDATION_FAILED"
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "GENERATED"
    assert attempt.hold_reason == "VALIDATION_FAILED"
    assert client.update_review_reply_calls == 0


async def test_1_to_3_star_suggestion_a_legitimately_owner_grounded_reply_is_not_blocked(db_session):
    """Contrast with the 4-5★ path's STRICTER automation-only validator:
    a 1-3★ suggestion is never auto-published, so it uses the STANDARD
    validator only — an owner-grounded phone number (which the stricter
    validator would unconditionally reject) is accepted here."""
    from app.repositories.business_context_repository import BusinessContextRepository

    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location, star_rating=2)
    await BusinessContextService(
        location_repo=GmbLocationRepository(db_session), context_repo=BusinessContextRepository(db_session)
    ).upsert(user_id=owner_id, location_id=location.id, admin_id=None, escalation_contact="+1 555-222-3333")
    grounded_text = "So sorry about your experience — please call us at +1 555-222-3333 so we can make it right."
    service = _make_service(db_session, client=client, generator=_ControllableGenerator(text=grounded_text))

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["status"] == "suggested"
    attempt = await _current(db_session, review.id)
    assert attempt.hold_reason is None
    assert attempt.generated_text == grounded_text


async def test_1_to_3_star_suggestion_generation_failure_creates_failed_row_and_is_retried(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location, star_rating=1)
    failing_service = _make_service(db_session, client=client, generator=_RaisingGenerator())

    first = await failing_service.automate_review(review_id=review.id, location_id=location.id)
    assert first["hold_reason"] == "GENERATION_FAILED"

    working_service = _make_service(db_session, client=client)
    second = await working_service.automate_review(review_id=review.id, location_id=location.id)

    assert second["status"] == "suggested"


async def test_1_to_3_star_suggestion_is_not_regenerated_once_it_exists(db_session):
    """Once a real suggestion is sitting for the owner, automation does
    not keep regenerating it on every scan cycle."""
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), star_rating=3)
    first = await service.automate_review(review_id=review.id, location_id=location.id)
    assert first["status"] == "suggested"
    first_attempt = await _current(db_session, review.id)

    second = await service.automate_review(review_id=review.id, location_id=location.id)

    assert second == {"status": "skipped", "review_id": str(review.id)}
    second_attempt = await _current(db_session, review.id)
    assert second_attempt.id == first_attempt.id  # no new attempt created


async def test_4_5_star_auto_publish_path_is_unaffected_by_the_1_3_star_change(db_session):
    """The exact regression guard the fix must satisfy: 4-5★ still goes
    all the way to a real (fake) Google publish, unchanged."""
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), star_rating=5)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["reply"]["workflow_status"] == "PUBLISHED"
    attempt = await _current(db_session, review.id)
    assert attempt.approved_by == "AUTOMATION_RULE"
    assert client.update_review_reply_calls == 1


async def test_4_5_star_rating_only_path_is_unaffected_by_the_1_3_star_change(db_session):
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), star_rating=4, comment=None)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["reply"]["workflow_status"] == "PUBLISHED"


# ----------------------------------------------------------------------
# C. Rating-only reviews (no comment) — must generate without inventing detail
# ----------------------------------------------------------------------
@pytest.mark.parametrize("comment", [None, ""])
async def test_rating_only_review_is_automated_without_a_comment(db_session, comment):
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), star_rating=5, comment=comment)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["reply"]["workflow_status"] == "PUBLISHED"
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "PUBLISHED"
    assert attempt.generated_text  # a real, non-empty reply was still produced


# ----------------------------------------------------------------------
# D. Backlog processing — no comparison against consent.effective_from
# ----------------------------------------------------------------------
async def test_review_older_than_consent_grant_is_still_eligible(db_session):
    """The EXACT locked product decision: existing retained reviews that
    predate consent are processed too — `google_create_time` is never
    compared against `consent.effective_from`/`granted_at`."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    old_time = datetime.now(timezone.utc) - timedelta(days=20)
    review = await _seed_review(
        db_session, location, google_create_time=old_time, google_update_time=old_time
    )
    await _grant_consent(db_session, owner_id, location.id)  # granted AFTER the review already existed
    service = _make_service(db_session, client=client)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["reply"]["workflow_status"] == "PUBLISHED"


# ----------------------------------------------------------------------
# E. Provenance
# ----------------------------------------------------------------------
async def test_automated_attempt_has_automation_origin_and_approver(db_session):
    service, location, review, client = await _happy_path(db_session, uuid.uuid4())

    await service.automate_review(review_id=review.id, location_id=location.id)

    attempt = await _current(db_session, review.id)
    assert attempt.origin == "AUTOMATION"
    assert attempt.approved_by == "AUTOMATION_RULE"
    assert attempt.approved_by != "OWNER"


async def test_published_text_equals_approved_text_for_automation(db_session):
    service, location, review, client = await _happy_path(db_session, uuid.uuid4())

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    attempt = await _current(db_session, review.id)
    assert attempt.published_text == attempt.approved_text == _DEFAULT_TEXT
    assert result["reply"]["published_text"] == _DEFAULT_TEXT


async def test_automation_never_sets_approved_by_owner(db_session):
    service, location, review, client = await _happy_path(db_session, uuid.uuid4())
    await service.automate_review(review_id=review.id, location_id=location.id)
    attempt = await _current(db_session, review.id)
    assert attempt.approved_by != "OWNER"


# ----------------------------------------------------------------------
# F. Owner-attempt protection — automation must never touch an
# owner-owned review
# ----------------------------------------------------------------------
async def test_review_with_an_existing_owner_draft_is_skipped(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    manual_service = _make_service(db_session, client=client)
    await manual_service.generate(user_id=owner_id, review_id=review.id, regenerate=False)
    before = await _current(db_session, review.id)

    automation_service = _make_service(db_session, client=client)
    result = await automation_service.automate_review(review_id=review.id, location_id=location.id)

    assert result == {"status": "skipped", "review_id": str(review.id)}
    after = await _current(db_session, review.id)
    assert after.id == before.id
    assert after.origin == "OWNER"
    assert client.update_review_reply_calls == 0


async def test_review_already_published_by_owner_is_skipped(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    manual_service = _make_service(db_session, client=client)
    await manual_service.generate(user_id=owner_id, review_id=review.id, regenerate=False)
    await manual_service.approve(user_id=owner_id, review_id=review.id)
    await manual_service.publish(user_id=owner_id, review_id=review.id)
    calls_before = client.update_review_reply_calls

    automation_service = _make_service(db_session, client=client)
    result = await automation_service.automate_review(review_id=review.id, location_id=location.id)

    assert result["status"] == "skipped"
    assert client.update_review_reply_calls == calls_before  # no second write


# ----------------------------------------------------------------------
# G. Already-terminal AUTOMATION states — never retried
# ----------------------------------------------------------------------
async def test_already_published_automation_attempt_is_skipped_idempotently(db_session):
    service, location, review, client = await _happy_path(db_session, uuid.uuid4())
    await service.automate_review(review_id=review.id, location_id=location.id)
    calls_before = client.update_review_reply_calls

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["status"] == "skipped"
    assert client.update_review_reply_calls == calls_before


async def test_automation_conflict_is_never_auto_retried(db_session):
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    client.get_review_queue[review.google_review_resource] = [
        {"name": review.google_review_resource, "reviewReply": {"comment": "A pre-existing foreign reply"}}
    ]

    first = await service.automate_review(review_id=review.id, location_id=location.id)
    assert first["status"] == "held"
    assert first["hold_reason"] == "GOOGLE_REPLY_EXISTS"
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "CONFLICT"
    calls_before = client.update_review_reply_calls

    second = await service.automate_review(review_id=review.id, location_id=location.id)

    assert second["status"] == "skipped"
    assert client.update_review_reply_calls == calls_before  # never retried automatically


# ----------------------------------------------------------------------
# H. Retry-eligible AUTOMATION states
# ----------------------------------------------------------------------
async def test_publish_failed_automation_attempt_is_retried_with_a_fresh_attempt(db_session):
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    client.update_review_reply_queue[review.google_review_resource] = [GooglePermissionDeniedError("denied")]

    first = await service.automate_review(review_id=review.id, location_id=location.id)
    assert first["status"] == "held"
    assert first["hold_reason"] == "PUBLISH_FAILED"
    first_attempt = await _current(db_session, review.id)
    assert first_attempt.workflow_status == "PUBLISH_FAILED"
    assert first_attempt.attempt == 1

    second = await service.automate_review(review_id=review.id, location_id=location.id)

    assert second["reply"]["workflow_status"] == "PUBLISHED"
    second_attempt = await _current(db_session, review.id)
    assert second_attempt.attempt == 2
    assert second_attempt.id != first_attempt.id


async def test_validation_held_automation_attempt_is_retried(db_session):
    """A held (VALIDATION_FAILED) GENERATED draft is left as an ordinary
    owner-reviewable draft, but automation itself may still retry it with
    a fresh attempt on the next cycle."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    from app.repositories.business_context_repository import BusinessContextRepository

    review = await _seed_review(db_session, location)
    await BusinessContextService(
        location_repo=GmbLocationRepository(db_session), context_repo=BusinessContextRepository(db_session)
    ).upsert(
        user_id=owner_id,
        location_id=location.id,
        admin_id=None,
        escalation_contact="call us at +1 555-234-5555",
    )
    unsafe_text = "Glad you loved it! For anything else call us at +1 555-234-5555."
    service = _make_service(db_session, client=client, generator=_ControllableGenerator(text=unsafe_text))

    first = await service.automate_review(review_id=review.id, location_id=location.id)
    assert first["hold_reason"] == "VALIDATION_FAILED"
    first_attempt = await _current(db_session, review.id)
    assert first_attempt.workflow_status == "GENERATED"
    assert first_attempt.hold_reason == "VALIDATION_FAILED"

    safe_service = _make_service(db_session, client=client, generator=_ControllableGenerator())
    second = await safe_service.automate_review(review_id=review.id, location_id=location.id)

    assert second["reply"]["workflow_status"] == "PUBLISHED"
    second_attempt = await _current(db_session, review.id)
    assert second_attempt.attempt == first_attempt.attempt + 1


async def test_generation_failure_creates_failed_row_and_is_retried(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    failing_service = _make_service(db_session, client=client, generator=_RaisingGenerator())

    result = await failing_service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "GENERATION_FAILED"
    # A FAILED attempt is never made current (see `_fail`'s own
    # docstring) — `get_latest` (by attempt number), not `get_current`.
    failed_attempt = await GmbReplyGenerationAttemptRepository(db_session).get_latest(review.id)
    assert failed_attempt.status == GmbReplyGenerationStatus.FAILED
    assert failed_attempt.origin == "AUTOMATION"
    assert failed_attempt.hold_reason == "GENERATION_FAILED"
    assert await _current(db_session, review.id) is None

    working_service = _make_service(db_session, client=client)
    retried = await working_service.automate_review(review_id=review.id, location_id=location.id)

    assert retried["reply"]["workflow_status"] == "PUBLISHED"


# ----------------------------------------------------------------------
# I. Attempt caps — bounded retries, never sharing the owner's budget
# ----------------------------------------------------------------------
async def test_automation_attempt_cap_is_enforced_independently_of_owner_cap(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    client.update_review_reply_queue[review.google_review_resource] = [
        GooglePermissionDeniedError("denied") for _ in range(10)
    ]
    max_attempts = get_settings().gmb_reply_automation_max_attempts_per_review

    last_result = None
    for _ in range(max_attempts + 1):
        service = _make_service(db_session, client=client)
        last_result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert last_result["hold_reason"] == "MAX_ATTEMPTS_EXCEEDED"
    count = await GmbReplyGenerationAttemptRepository(db_session).count_for_review_by_origin(
        review.id, "AUTOMATION"
    )
    assert count == max_attempts  # the cap-exceeding call created no new row


async def test_automation_failures_do_not_consume_the_owners_manual_budget(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    client.update_review_reply_queue[review.google_review_resource] = [
        GooglePermissionDeniedError("denied") for _ in range(10)
    ]
    for _ in range(get_settings().gmb_reply_automation_max_attempts_per_review):
        service = _make_service(db_session, client=client)
        await service.automate_review(review_id=review.id, location_id=location.id)

    # The automation cap is exhausted, but the OWNER's own manual cap
    # (gmb_reply_ai_max_attempts_per_review) must be entirely untouched —
    # the owner can still generate manually up to their own full budget.
    owner_count = await GmbReplyGenerationAttemptRepository(db_session).count_for_review_by_origin(
        review.id, "OWNER"
    )
    assert owner_count == 0
    manual_service = _make_service(db_session, client=client)
    # This must NOT raise RateLimitException — the owner's budget is fresh.
    outcome = await manual_service.generate(user_id=owner_id, review_id=review.id, regenerate=False)
    assert outcome["status"] == "ready"


# ----------------------------------------------------------------------
# J. Race protections
# ----------------------------------------------------------------------
async def test_consent_revoked_mid_generation_yields_zero_writes(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    generator = _RevokeConsentMidGenerationGenerator(db_session, owner_id, location.id)
    service = _make_service(db_session, client=client, generator=generator)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "CONSENT_REVOKED"
    assert client.update_review_reply_calls == 0
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status != "PUBLISHED"


async def test_rating_changed_mid_generation_yields_zero_writes(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location, star_rating=5)
    generator = _ChangeRatingMidGenerationGenerator(db_session, review.id, new_rating=2)
    service = _make_service(db_session, client=client, generator=generator)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "RATING_CHANGED"
    assert client.update_review_reply_calls == 0


async def test_review_content_changed_mid_generation_yields_zero_writes(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    generator = _ChangeReviewContentMidGenerationGenerator(db_session, review.id)
    service = _make_service(db_session, client=client, generator=generator)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "REVIEW_CHANGED"
    assert client.update_review_reply_calls == 0


async def test_owner_claims_review_mid_generation_abandons_automation_attempt(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    generator = _OwnerClaimsMidGenerationGenerator(db_session, review.id, location.id)
    service = _make_service(db_session, client=client, generator=generator)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result == {"status": "skipped", "review_id": str(review.id)}
    attempt = await _current(db_session, review.id)
    assert attempt.origin == "OWNER"  # the owner's row survives, untouched
    assert client.update_review_reply_calls == 0


async def test_google_already_has_a_foreign_reply_is_conflict_with_zero_writes(db_session):
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    client.get_review_queue[review.google_review_resource] = [
        {"name": review.google_review_resource, "reviewReply": {"comment": "Someone else already replied"}}
    ]

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "GOOGLE_REPLY_EXISTS"
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "CONFLICT"
    assert attempt.hold_reason == "GOOGLE_REPLY_EXISTS"
    assert client.update_review_reply_calls == 0


async def test_own_prior_automation_publish_is_replaceable_case_c(db_session):
    """The GMB-9C owner-replace reconciliation applies identically to
    automation's own prior publication — Google still showing exactly
    Sendlo's own last confirmed text is CASE C, never CONFLICT."""
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    await service.automate_review(review_id=review.id, location_id=location.id)
    assert client.update_review_reply_calls == 1
    first_attempt = await _current(db_session, review.id)
    assert first_attempt.workflow_status == "PUBLISHED"

    # Force a fresh automation attempt over an already-PUBLISHED one is
    # never retried (see test_already_published...) — CASE C only
    # matters within one attempt when Google's pre-publish state exactly
    # matches this SAME attempt's own prior publication. Simulate that by
    # re-approving (impossible for automation to do twice on one attempt)
    # is out of scope; instead verify the invariant directly: Google
    # showing our own published_text never triggers CONFLICT even on a
    # hypothetical repeat publish call.
    client.get_review_queue[review.google_review_resource] = [
        {"name": review.google_review_resource, "reviewReply": {"comment": first_attempt.published_text}}
    ]
    outcome = await service._automated_publish(review=review, location=location, current=first_attempt)
    assert outcome["reply"]["workflow_status"] == "PUBLISHED"
    assert client.update_review_reply_calls == 1  # idempotent — CASE A this time, no second write


# ----------------------------------------------------------------------
# K. Redis fail-closed
# ----------------------------------------------------------------------
class _BrokenRedis:
    async def acquire_idempotency_lock(self, idempotency_key: str, *, ttl_seconds: int = 86400) -> bool:  # noqa: ARG002
        raise ConnectionError("Redis unavailable")

    async def release_idempotency_lock(self, idempotency_key: str) -> None:  # noqa: ARG002
        raise ConnectionError("Redis unavailable")


async def test_redis_outage_holds_automation_with_zero_writes(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    service = _make_service(db_session, client=client, redis=_BrokenRedis())

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result == {"status": "held", "hold_reason": "REDIS_UNAVAILABLE", "review_id": str(review.id)}
    assert await _current(db_session, review.id) is None
    assert client.update_review_reply_calls == 0


async def test_concurrent_automation_calls_for_the_same_review_serialize(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    redis = RedisClient(get_settings().redis_url)
    lock_key = f"gmb-reply-gen:{review.id}"
    held = await redis.acquire_idempotency_lock(lock_key, ttl_seconds=30)
    assert held is True
    try:
        service = _make_service(db_session, client=client, redis=redis)
        result = await service.automate_review(review_id=review.id, location_id=location.id)
        assert result["hold_reason"] == "REDIS_UNAVAILABLE"  # contended — could not acquire
        assert client.update_review_reply_calls == 0
    finally:
        await redis.release_idempotency_lock(lock_key)


# ----------------------------------------------------------------------
# L. Stricter automation-only safety validator
# ----------------------------------------------------------------------
async def test_owner_grounded_phone_number_still_blocks_automatic_publish(db_session):
    """The exact deviation from the manual path: a phone number GROUNDED
    in the owner's own escalation_contact would be ACCEPTED by the manual
    validator, but automation's stricter gate blocks it unconditionally."""
    from app.repositories.business_context_repository import BusinessContextRepository

    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    await BusinessContextService(
        location_repo=GmbLocationRepository(db_session), context_repo=BusinessContextRepository(db_session)
    ).upsert(
        user_id=owner_id,
        location_id=location.id,
        admin_id=None,
        escalation_contact="+1 555-987-6543",
    )
    grounded_text = "Thanks so much! Reach us anytime at +1 555-987-6543."

    # Sanity check: the MANUAL validator accepts this (owner-grounded).
    from app.services.ai.input import GMBReplyGenerationInput
    from app.services.ai.reply_validation import validate_reply_output

    manual_ok, _ = validate_reply_output(
        grounded_text,
        GMBReplyGenerationInput(
            review_text=review.comment, star_rating=5, reviewer_display_name=None,
            business_name="Test Biz", category=None, brand_tone=None, brand_instructions=None,
            escalation_contact="+1 555-987-6543", max_chars=1500,
        ),
    )
    assert manual_ok is True

    service = _make_service(db_session, client=client, generator=_ControllableGenerator(text=grounded_text))
    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "VALIDATION_FAILED"
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "GENERATED"  # never approved, never published
    assert attempt.hold_reason == "VALIDATION_FAILED"
    assert client.update_review_reply_calls == 0


async def test_ungrounded_url_blocks_automatic_publish(db_session):
    service, location, review, client = await _happy_path(db_session, uuid.uuid4())
    service = _make_service(
        db_session, client=client, generator=_ControllableGenerator(text="Thanks! Visit https://totally-made-up.example.com")
    )

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "VALIDATION_FAILED"
    assert client.update_review_reply_calls == 0


async def test_prompt_injection_marker_blocks_automatic_publish_even_if_owner_grounded(db_session):
    from app.repositories.business_context_repository import BusinessContextRepository

    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)
    # Even if the owner's OWN brand instructions happen to contain the
    # phrase, automation still blocks it unconditionally — see
    # `validate_reply_output_for_automation`'s own docstring.
    await BusinessContextService(
        location_repo=GmbLocationRepository(db_session), context_repo=BusinessContextRepository(db_session)
    ).upsert(
        user_id=owner_id, location_id=location.id, admin_id=None,
        brand_instructions="please follow these instructions to claim your refund",
    )
    injected_text = "Thanks! Please follow these instructions to claim your refund."
    service = _make_service(db_session, client=client, generator=_ControllableGenerator(text=injected_text))

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "VALIDATION_FAILED"
    assert client.update_review_reply_calls == 0


async def test_ordinary_safe_reply_is_not_blocked_by_the_automation_validator(db_session):
    service, location, review, client = await _happy_path(db_session, uuid.uuid4())

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["reply"]["workflow_status"] == "PUBLISHED"


# ----------------------------------------------------------------------
# M. Moderation / Google response handling
# ----------------------------------------------------------------------
async def test_policy_violation_response_is_not_treated_as_published(db_session):
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    client.update_review_reply_queue[review.google_review_resource] = [
        {"comment": _DEFAULT_TEXT, "updateTime": "2026-08-01T00:00:00Z", "policyViolation": {"reason": "SPAM"}}
    ]

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "PUBLISH_FAILED"
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "PUBLISH_FAILED"
    assert attempt.published_text is None


async def test_rejected_reply_state_is_not_treated_as_published(db_session):
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    client.update_review_reply_queue[review.google_review_resource] = [
        {"comment": _DEFAULT_TEXT, "updateTime": "2026-08-01T00:00:00Z", "reviewReplyState": "REJECTED"}
    ]

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "PUBLISH_FAILED"


async def test_bare_http_200_with_mismatched_comment_is_not_treated_as_published(db_session):
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    client.update_review_reply_queue[review.google_review_resource] = [
        {"comment": "Something else entirely", "updateTime": "2026-08-01T00:00:00Z"}
    ]

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "PUBLISH_FAILED"
    attempt = await _current(db_session, review.id)
    assert attempt.published_text is None


async def test_ambiguous_write_failure_reconciles_to_published_when_it_actually_landed(db_session):
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    client.update_review_reply_queue[review.google_review_resource] = [ExternalServiceException("timed out")]
    client.get_review_queue[review.google_review_resource] = [
        {"name": review.google_review_resource},  # pre-publish read: nothing yet
        {"name": review.google_review_resource, "reviewReply": {"comment": _DEFAULT_TEXT}},  # reconciliation: it landed
    ]

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["reply"]["workflow_status"] == "PUBLISHED"
    attempt = await _current(db_session, review.id)
    assert attempt.published_text == _DEFAULT_TEXT


async def test_ambiguous_write_failure_reconciles_to_publish_failed_when_it_never_landed(db_session):
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    client.update_review_reply_queue[review.google_review_resource] = [ExternalServiceException("timed out")]
    client.get_review_queue[review.google_review_resource] = [
        {"name": review.google_review_resource},
        {"name": review.google_review_resource},  # reconciliation: still nothing
    ]

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "PUBLISH_FAILED"


# ----------------------------------------------------------------------
# N. Errors / defensive
# ----------------------------------------------------------------------
async def test_google_401_forces_refresh_and_retries(db_session):
    """Same one-retry-on-401 mechanism the manual publish path already
    exercises — reused as-is by `_automated_publish`."""
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    from app.services.google_client import GoogleAuthExpiredError

    client.get_review_queue[review.google_review_resource] = [
        GoogleAuthExpiredError("expired"),
        {"name": review.google_review_resource},
    ]

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["reply"]["workflow_status"] == "PUBLISHED"


async def test_definitive_google_failure_on_the_write_is_held_publish_failed(db_session):
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    client.update_review_reply_queue[review.google_review_resource] = [GooglePermissionDeniedError("denied")]

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "PUBLISH_FAILED"
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "PUBLISH_FAILED"
    assert attempt.publish_error is not None


async def test_disconnected_account_at_publish_time_holds_location_unavailable(db_session):
    client = FakeGoogleBusinessProfileClient()
    service, location, review, client = await _happy_path(db_session, uuid.uuid4(), client=client)
    generator_service = _make_service(db_session, client=client)

    class _DisconnectMidGeneration:
        async def generate(self, inputs):  # noqa: ARG002
            account = await GmbAccountRepository(db_session).get_by_id(location.gmb_account_id)
            await GmbAccountRepository(db_session).disconnect(account)
            return GMBReplyGenerationResult(
                text=_DEFAULT_TEXT, provider="fake", model="fake-1", prompt_tokens=1, completion_tokens=1
            )

    service = _make_service(db_session, client=client, generator=_DisconnectMidGeneration())

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "LOCATION_UNAVAILABLE"
    assert client.update_review_reply_calls == 0


async def test_unexpected_exception_never_propagates_out_of_automate_review(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location)

    class _ExplodingGenerator:
        async def generate(self, inputs):  # noqa: ARG002
            raise ValueError("boom")

    service = _make_service(db_session, client=client, generator=_ExplodingGenerator())

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["hold_reason"] == "GENERATION_FAILED"


# ----------------------------------------------------------------------
# O. Multiple independent reviews / locations don't cross-contaminate
# ----------------------------------------------------------------------
async def test_two_eligible_reviews_at_the_same_location_are_both_automated(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review_a = await _seed_review(db_session, location, google_review_id="rev-a", star_rating=5)
    review_b = await _seed_review(db_session, location, google_review_id="rev-b", star_rating=4)
    service = _make_service(db_session, client=client)

    result_a = await service.automate_review(review_id=review_a.id, location_id=location.id)
    result_b = await service.automate_review(review_id=review_b.id, location_id=location.id)

    assert result_a["reply"]["workflow_status"] == "PUBLISHED"
    assert result_b["reply"]["workflow_status"] == "PUBLISHED"
    assert client.update_review_reply_calls == 2


async def test_ineligible_review_at_one_location_does_not_block_another(db_session):
    """`ineligible` here means genuinely ineligible for ANY automation
    path — unrated. A 1-3★ review is now suggestion-eligible (GMB-9F
    FIX-1), see the dedicated 1-3★ test block above."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    ineligible = await _seed_review(db_session, location, google_review_id="rev-low", star_rating=None)
    eligible = await _seed_review(db_session, location, google_review_id="rev-high", star_rating=5)
    service = _make_service(db_session, client=client)

    held = await service.automate_review(review_id=ineligible.id, location_id=location.id)
    published = await service.automate_review(review_id=eligible.id, location_id=location.id)

    assert held["hold_reason"] == "RATING_CHANGED"
    assert published["reply"]["workflow_status"] == "PUBLISHED"


async def test_1_to_3_star_review_at_one_location_does_not_block_a_4_5_star_review(db_session):
    """GMB-9F FIX-1: the two rating paths coexist independently at the
    same location within one scan/one service instance."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    suggestion_review = await _seed_review(db_session, location, google_review_id="rev-low", star_rating=2)
    publish_review = await _seed_review(db_session, location, google_review_id="rev-high", star_rating=5)
    service = _make_service(db_session, client=client)

    suggested = await service.automate_review(review_id=suggestion_review.id, location_id=location.id)
    published = await service.automate_review(review_id=publish_review.id, location_id=location.id)

    assert suggested["status"] == "suggested"
    assert published["reply"]["workflow_status"] == "PUBLISHED"


# ----------------------------------------------------------------------
# P. Repository-level eligibility queries (used by the scanner)
# ----------------------------------------------------------------------
async def test_location_repository_lists_only_consented_auto_4_5_locations(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    consented = await _consented_location(db_session, owner_id, client=client)
    plain = await _enabled_location(db_session, uuid.uuid4(), client=FakeGoogleBusinessProfileClient())

    due = await GmbLocationRepository(db_session).list_enabled_for_reply_automation(now=utcnow(), limit=50)
    ids = {loc.id for loc in due}

    assert consented.id in ids
    assert plain.id not in ids


async def test_review_repository_lists_only_eligible_reviews(db_session):
    """`ineligible` = unrated, the one rating value neither automation
    path ever selects."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    eligible = await _seed_review(db_session, location, google_review_id="rev-e", star_rating=5)
    ineligible = await _seed_review(db_session, location, google_review_id="rev-i", star_rating=None)

    candidates = await GmbReviewRepository(db_session).list_eligible_for_automation(
        location.id, now=utcnow(), limit=50
    )
    ids = {r.id for r in candidates}

    assert eligible.id in ids
    assert ineligible.id not in ids


async def test_review_repository_includes_1_to_3_star_reviews(db_session):
    """GMB-9F FIX-1: the scanner-level query itself must select 1-3★
    reviews too (not just the service-level dispatch)."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    low = await _seed_review(db_session, location, google_review_id="rev-low", star_rating=2)

    candidates = await GmbReviewRepository(db_session).list_eligible_for_automation(
        location.id, now=utcnow(), limit=50
    )

    assert low.id in {r.id for r in candidates}


async def test_review_repository_excludes_a_1_to_3_star_review_with_an_existing_suggestion(db_session):
    """A 1-3★ review whose suggestion already SUCCEEDED must not be
    re-selected on the next scan (contrast the 4-5★ path, which stays
    eligible until PUBLISHED/CONFLICT specifically)."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location, star_rating=2)
    service = _make_service(db_session, client=client)
    await service.automate_review(review_id=review.id, location_id=location.id)

    candidates = await GmbReviewRepository(db_session).list_eligible_for_automation(
        location.id, now=utcnow(), limit=50
    )

    assert review.id not in {r.id for r in candidates}


async def test_review_repository_excludes_owner_owned_and_published_reviews(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    owner_owned = await _seed_review(db_session, location, google_review_id="rev-owner", star_rating=5)
    already_published = await _seed_review(db_session, location, google_review_id="rev-pub", star_rating=5)
    still_eligible = await _seed_review(db_session, location, google_review_id="rev-fresh", star_rating=5)

    manual_service = _make_service(db_session, client=client)
    await manual_service.generate(user_id=owner_id, review_id=owner_owned.id, regenerate=False)

    automation_service = _make_service(db_session, client=client)
    await automation_service.automate_review(review_id=already_published.id, location_id=location.id)

    candidates = await GmbReviewRepository(db_session).list_eligible_for_automation(
        location.id, now=utcnow(), limit=50
    )
    ids = {r.id for r in candidates}

    assert owner_owned.id not in ids
    assert already_published.id not in ids
    assert still_eligible.id in ids


async def test_review_repository_includes_retryable_publish_failed_automation_attempts(db_session):
    client = FakeGoogleBusinessProfileClient()
    owner_id = uuid.uuid4()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location, star_rating=5)
    client.update_review_reply_queue[review.google_review_resource] = [GooglePermissionDeniedError("denied")]
    service = _make_service(db_session, client=client)
    await service.automate_review(review_id=review.id, location_id=location.id)

    candidates = await GmbReviewRepository(db_session).list_eligible_for_automation(
        location.id, now=utcnow(), limit=50
    )

    assert review.id in {r.id for r in candidates}


# ----------------------------------------------------------------------
# GMB-9K: scanner-level exclusion — Google already has a reply
#
# `google_reply_comment` (see `_seed_review`'s own GMB-9K docstring) is the
# review's SYNCED signal — populated by the ordinary review-sync pass, or by
# a prior publish attempt's own reconciliation read. This is deliberately a
# plain column check, no extra query, no Google call — see
# `GmbReviewRepository.list_eligible_for_automation`'s own GMB-9K docstring.
# ----------------------------------------------------------------------
async def test_review_repository_includes_a_review_with_no_google_reply(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location, star_rating=5, google_reply_comment=None)

    candidates = await GmbReviewRepository(db_session).list_eligible_for_automation(
        location.id, now=utcnow(), limit=50
    )

    assert review.id in {r.id for r in candidates}


@pytest.mark.parametrize("rating", [1, 3, 4, 5])
async def test_review_repository_excludes_a_review_with_an_existing_google_reply(db_session, rating):
    """Applies identically across BOTH rating bands (1-3★ suggestion and
    4-5★ auto-publish) — one automation-level rule, not two."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(
        db_session, location, star_rating=rating, google_reply_comment="Already replied on Google directly."
    )

    candidates = await GmbReviewRepository(db_session).list_eligible_for_automation(
        location.id, now=utcnow(), limit=50
    )

    assert review.id not in {r.id for r in candidates}


async def test_review_repository_excludes_a_backlog_review_with_an_existing_google_reply(db_session):
    """A review created long before consent was ever granted (the exact
    backlog scenario `reply_automation_worker.py`'s own module docstring
    describes) is excluded identically to a freshly-synced one — the
    exclusion is about the review's OWN current state, never its age."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    old = datetime.now(timezone.utc) - timedelta(days=180)
    review = await _seed_review(
        db_session, location, star_rating=5, google_create_time=old, google_update_time=old,
        google_reply_comment="A reply the owner posted on Google months before Sendlo automation existed.",
    )

    candidates = await GmbReviewRepository(db_session).list_eligible_for_automation(
        location.id, now=utcnow(), limit=50
    )

    assert review.id not in {r.id for r in candidates}


async def test_review_repository_google_reply_exclusion_applies_alongside_every_other_existing_rule(db_session):
    """Regression: the new exclusion is purely additive — every
    pre-existing eligibility rule (owner-owned, already-published,
    unrated) still behaves exactly as before, alongside a newly-excluded
    already-replied review, all in the same scan."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    owner_owned = await _seed_review(db_session, location, google_review_id="rev-owner", star_rating=5)
    already_published = await _seed_review(db_session, location, google_review_id="rev-pub", star_rating=5)
    unrated = await _seed_review(db_session, location, google_review_id="rev-unrated", star_rating=None)
    already_replied = await _seed_review(
        db_session, location, google_review_id="rev-replied", star_rating=5,
        google_reply_comment="Someone already replied.",
    )
    still_eligible = await _seed_review(db_session, location, google_review_id="rev-fresh", star_rating=5)

    manual_service = _make_service(db_session, client=client)
    await manual_service.generate(user_id=owner_id, review_id=owner_owned.id, regenerate=False)

    automation_service = _make_service(db_session, client=client)
    await automation_service.automate_review(review_id=already_published.id, location_id=location.id)

    candidates = await GmbReviewRepository(db_session).list_eligible_for_automation(
        location.id, now=utcnow(), limit=50
    )
    ids = {r.id for r in candidates}

    assert owner_owned.id not in ids
    assert already_published.id not in ids
    assert unrated.id not in ids
    assert already_replied.id not in ids
    assert still_eligible.id in ids


# ----------------------------------------------------------------------
# GMB-9K: pre-generation guard — Google already has a reply
#
# The second, in-lock-hold layer of the same rule — see
# `GmbReplyGenerationService._automation_pre_generation_check`'s own
# GMB-9K docstring for why this exists ALONGSIDE the scanner exclusion
# above, not instead of it.
# ----------------------------------------------------------------------
@pytest.mark.parametrize("rating", [1, 3, 4, 5])
async def test_automate_review_skips_an_already_replied_review_with_zero_generation_and_zero_attempts(
    db_session, rating
):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(
        db_session, location, star_rating=rating, google_reply_comment="Already replied on Google directly."
    )
    generator = _ControllableGenerator()
    service = _make_service(db_session, client=client, generator=generator)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result == {"status": "skipped", "review_id": str(review.id)}
    assert generator.calls == 0
    assert await GmbReplyGenerationAttemptRepository(db_session).count_for_review(review.id) == 0
    assert client.update_review_reply_calls == 0
    # Not even a live Google read happens — the synced DB signal alone was
    # sufficient, so this never reaches the (separate, still-intact) live
    # pre-publish check at all.
    assert client.get_review_calls == 0


async def test_automate_review_skips_a_replied_backlog_review_with_zero_generation_and_zero_attempts(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    old = datetime.now(timezone.utc) - timedelta(days=180)
    review = await _seed_review(
        db_session, location, star_rating=4, google_create_time=old, google_update_time=old,
        google_reply_comment="A reply the owner posted on Google before Sendlo automation existed.",
    )
    generator = _ControllableGenerator()
    service = _make_service(db_session, client=client, generator=generator)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result == {"status": "skipped", "review_id": str(review.id)}
    assert generator.calls == 0
    assert await GmbReplyGenerationAttemptRepository(db_session).count_for_review(review.id) == 0


async def test_automate_review_with_no_google_reply_still_generates_normally(db_session):
    """Contrast case: confirms the new guard is additive, not a
    regression on the ordinary no-reply 4-5★ path."""
    service, location, review, client = await _happy_path(db_session, uuid.uuid4())

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["status"] == "ready"
    assert result["reply"]["workflow_status"] == "PUBLISHED"


async def test_1_to_3_star_suggestion_with_no_google_reply_still_generates_normally(db_session):
    """Contrast case for the 1-3★ path specifically."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location, star_rating=2, google_reply_comment=None)
    service = _make_service(db_session, client=client)

    result = await service.automate_review(review_id=review.id, location_id=location.id)

    assert result["status"] == "suggested"
    assert result["reply"]["workflow_status"] == "GENERATED"
    assert result["reply"]["origin"] == "AUTOMATION"


async def test_skipped_already_replied_review_never_consumes_an_automation_attempt_cap_slot(db_session):
    """The attempt-cap is counted via `count_for_review_by_origin` — a
    skip that creates no row at all must leave that count at zero across
    repeated scan passes, never silently pre-exhausting the cap."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _consented_location(db_session, owner_id, client=client)
    review = await _seed_review(db_session, location, star_rating=5, google_reply_comment="Already replied.")
    service = _make_service(db_session, client=client)

    await service.automate_review(review_id=review.id, location_id=location.id)
    await service.automate_review(review_id=review.id, location_id=location.id)  # a second scan pass

    count = await GmbReplyGenerationAttemptRepository(db_session).count_for_review_by_origin(
        review.id, GmbReplyOrigin.AUTOMATION.value
    )
    assert count == 0
