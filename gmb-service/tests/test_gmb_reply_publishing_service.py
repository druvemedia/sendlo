"""Service-layer tests for `GmbReplyGenerationService.publish` (GMB-5) —
Google review reply publishing. Run against the real migrated `gmb` schema
via the rollback `db_session` fixture, with `FakeGoogleBusinessProfileClient`
standing in for Google (never a real Google server — this project's
Business Profile API access remains pending Google approval, same posture
as every other GMB phase). Real Redis is used for the concurrency-lock
tests, a fresh `RedisClient` per test, never the app's shared singleton.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import get_settings
from app.models.enums import GmbReplyWorkflowStatus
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
from app.services.gmb_reply_generation_service import (
    GmbReplyGenerationService,
    _APPROVE_ALREADY_PAST_DRAFT_MESSAGE,
    _REPLY_CONFLICT_MESSAGE,
)
from app.services.google_client import (
    GoogleAuthExpiredError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
)
from app.services.location_service import LocationService
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.exceptions import ConflictException, ExternalServiceException, NotFoundException
from sendlo_shared.redis import RedisClient
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio


class _FixedTextGenerator:
    def __init__(self, text: str = "Thank you so much for your kind review!") -> None:
        self._text = text

    async def generate(self, inputs):  # noqa: ARG002
        from app.services.ai.input import GMBReplyGenerationResult

        return GMBReplyGenerationResult(
            text=self._text, provider="fake", model="fake-1", prompt_tokens=1, completion_tokens=1
        )


async def _enabled_location_with_review(db_session, user_id, *, client: FakeGoogleBusinessProfileClient):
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


def _make_service(db, *, client: FakeGoogleBusinessProfileClient, redis=None) -> GmbReplyGenerationService:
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
        generator=_FixedTextGenerator(),
        consent_repo=GmbReplyAutomationConsentRepository(db),
    )


async def _approved_review(db_session, owner_id, *, client: FakeGoogleBusinessProfileClient | None = None):
    """Seeds a location+review, runs it through generate() -> approve(),
    and returns (service, review, client) with the approved text fixed at
    "Thank you so much for your kind review!"."""
    client = client or FakeGoogleBusinessProfileClient()
    _location, review = await _enabled_location_with_review(db_session, owner_id, client=client)
    service = _make_service(db_session, client=client)
    await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)
    await service.approve(user_id=owner_id, review_id=review.id)
    return service, review, client


async def _published_reply(db_session, owner_id, *, client: FakeGoogleBusinessProfileClient | None = None):
    """A reply that has gone all the way to `PUBLISHED` via a real
    (fake) Google write."""
    client = client or FakeGoogleBusinessProfileClient()
    service, review, client = await _approved_review(db_session, owner_id, client=client)
    await service.publish(user_id=owner_id, review_id=review.id)
    return service, review, client


async def _publish_failed_reply(db_session, owner_id, *, client: FakeGoogleBusinessProfileClient | None = None):
    """A reply whose publish attempt DEFINITIVELY failed (same shape as
    `test_403_on_write_is_a_controlled_failure`)."""
    client = client or FakeGoogleBusinessProfileClient()
    service, review, client = await _approved_review(db_session, owner_id, client=client)
    client.update_review_reply_queue[review.google_review_resource] = [GooglePermissionDeniedError("denied")]
    with pytest.raises(ExternalServiceException):
        await service.publish(user_id=owner_id, review_id=review.id)
    status = await service.get_status(user_id=owner_id, review_id=review.id)
    assert status["reply"]["workflow_status"] == "PUBLISH_FAILED"  # sanity: the helper built what it claims to
    return service, review, client


async def _conflict_reply(db_session, owner_id, *, client: FakeGoogleBusinessProfileClient | None = None):
    """A reply that landed in `CONFLICT` — Google already holds a
    different reply (same shape as
    `test_conflict_never_overwrites_the_existing_google_reply`)."""
    client = client or FakeGoogleBusinessProfileClient()
    service, review, client = await _approved_review(db_session, owner_id, client=client)
    client.get_review_queue[review.google_review_resource] = [
        {"name": review.google_review_resource, "reviewReply": {"comment": "A totally different, pre-existing reply"}}
    ]
    with pytest.raises(ConflictException):
        await service.publish(user_id=owner_id, review_id=review.id)
    status = await service.get_status(user_id=owner_id, review_id=review.id)
    assert status["reply"]["workflow_status"] == "CONFLICT"  # sanity: the helper built what it claims to
    return service, review, client


# ----------------------------------------------------------------------
# Authorization (1-6)
# ----------------------------------------------------------------------
async def test_owner_can_publish_approved_reply(db_session):
    owner_id = uuid.uuid4()
    service, review, client = await _approved_review(db_session, owner_id)

    outcome = await service.publish(user_id=owner_id, review_id=review.id)

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"
    assert client.update_review_reply_calls == 1


async def test_non_owner_cannot_publish(db_session):
    owner_id = uuid.uuid4()
    service, review, _client = await _approved_review(db_session, owner_id)

    with pytest.raises(NotFoundException):
        await service.publish(user_id=uuid.uuid4(), review_id=review.id)


async def test_generated_only_draft_cannot_publish(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    _location, review = await _enabled_location_with_review(db_session, owner_id, client=client)
    service = _make_service(db_session, client=client)
    await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)

    with pytest.raises(ConflictException):
        await service.publish(user_id=owner_id, review_id=review.id)
    assert client.update_review_reply_calls == 0


async def test_edited_only_draft_cannot_publish(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    _location, review = await _enabled_location_with_review(db_session, owner_id, client=client)
    service = _make_service(db_session, client=client)
    await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)
    await service.edit(user_id=owner_id, review_id=review.id, reply_text="An edited but unapproved reply.")

    with pytest.raises(ConflictException):
        await service.publish(user_id=owner_id, review_id=review.id)
    assert client.update_review_reply_calls == 0


async def test_publishing_a_nonexistent_review_is_not_found(db_session):
    service = _make_service(db_session, client=FakeGoogleBusinessProfileClient())
    with pytest.raises(NotFoundException):
        await service.publish(user_id=uuid.uuid4(), review_id=uuid.uuid4())


async def test_conflict_state_cannot_publish_without_re_approval(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.get_review_queue[review.google_review_resource] = [
        {"name": review.google_review_resource, "reviewReply": {"comment": "A pre-existing different reply"}}
    ]
    with pytest.raises(ConflictException):
        await service.publish(user_id=owner_id, review_id=review.id)

    # Still CONFLICT — cannot publish again without an explicit edit+approve.
    with pytest.raises(ConflictException):
        await service.publish(user_id=owner_id, review_id=review.id)
    assert client.update_review_reply_calls == 0


# ----------------------------------------------------------------------
# Approval / text immutability (7-10)
# ----------------------------------------------------------------------
async def test_approved_text_is_exactly_what_reaches_google(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    _location, review = await _enabled_location_with_review(db_session, owner_id, client=client)
    service = _make_service(db_session, client=client)
    await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)
    await service.edit(user_id=owner_id, review_id=review.id, reply_text="A very specific owner-approved reply.")
    await service.approve(user_id=owner_id, review_id=review.id)

    await service.publish(user_id=owner_id, review_id=review.id)

    assert client.update_review_reply_call_log[-1] == (
        review.google_review_resource,
        "A very specific owner-approved reply.",
    )


async def test_publish_endpoint_service_method_takes_no_free_text_parameter(db_session):
    """GMB-5 Step 2/16: `publish` accepts only `user_id`/`review_id` — no
    way to pass arbitrary text through this method at all."""
    import inspect

    params = inspect.signature(GmbReplyGenerationService.publish).parameters
    assert set(params) - {"self"} == {"user_id", "review_id"}


async def test_approval_state_is_required_before_publish_is_reachable(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    _location, review = await _enabled_location_with_review(db_session, owner_id, client=client)
    service = _make_service(db_session, client=client)

    with pytest.raises(ConflictException):
        await service.publish(user_id=owner_id, review_id=review.id)


async def test_editing_after_approval_but_before_publish_changes_what_gets_sent(db_session):
    """Confirms the immutability guarantee is about WHICH text is
    approved at the moment of publish, not that editing is impossible —
    editing after approval reverts to EDITED (GMB-4 behavior), and a
    SUBSEQUENT re-approval + publish sends the NEW text, never a stale one."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    _location, review = await _enabled_location_with_review(db_session, owner_id, client=client)
    service = _make_service(db_session, client=client)
    await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)
    await service.approve(user_id=owner_id, review_id=review.id)

    await service.edit(user_id=owner_id, review_id=review.id, reply_text="Changed my mind on the wording.")
    with pytest.raises(ConflictException):
        await service.publish(user_id=owner_id, review_id=review.id)
    assert client.update_review_reply_calls == 0

    await service.approve(user_id=owner_id, review_id=review.id)
    await service.publish(user_id=owner_id, review_id=review.id)
    assert client.update_review_reply_call_log[-1][1] == "Changed my mind on the wording."


# ----------------------------------------------------------------------
# Google success / reconciliation (11-14)
# ----------------------------------------------------------------------
async def test_no_existing_reply_publishes_successfully(db_session):
    owner_id = uuid.uuid4()
    service, review, client = await _approved_review(db_session, owner_id)

    outcome = await service.publish(user_id=owner_id, review_id=review.id)

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"
    assert client.get_review_calls == 1
    assert client.update_review_reply_calls == 1


async def test_google_response_is_reconciled_onto_the_review_row(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.update_review_reply_queue[review.google_review_resource] = [
        {"comment": "Thank you so much for your kind review!", "updateTime": "2026-08-05T00:00:00Z", "reviewReplyState": "PUBLISHED"}
    ]

    await service.publish(user_id=owner_id, review_id=review.id)

    reloaded = await GmbReviewRepository(db_session).get_owned_by_user(review_id=review.id, user_id=owner_id)
    assert reloaded.google_reply_comment == "Thank you so much for your kind review!"
    assert reloaded.google_reply_state == "PUBLISHED"


async def test_published_state_persisted(db_session):
    owner_id = uuid.uuid4()
    service, review, _client = await _approved_review(db_session, owner_id)

    outcome = await service.publish(user_id=owner_id, review_id=review.id)

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"


async def test_published_at_persisted(db_session):
    owner_id = uuid.uuid4()
    service, review, _client = await _approved_review(db_session, owner_id)

    outcome = await service.publish(user_id=owner_id, review_id=review.id)

    assert outcome["reply"]["published_at"] is not None


# ----------------------------------------------------------------------
# Idempotency (15-17)
# ----------------------------------------------------------------------
async def test_google_already_has_exact_approved_text_skips_the_write(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.get_review_queue[review.google_review_resource] = [
        {
            "name": review.google_review_resource,
            "reviewReply": {"comment": "Thank you so much for your kind review!", "updateTime": "2026-08-01T00:00:00Z"},
        }
    ]

    outcome = await service.publish(user_id=owner_id, review_id=review.id)

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"
    assert client.update_review_reply_calls == 0  # no unnecessary write


async def test_repeated_publish_after_published_is_deterministic(db_session):
    owner_id = uuid.uuid4()
    service, review, client = await _approved_review(db_session, owner_id)
    first = await service.publish(user_id=owner_id, review_id=review.id)

    second = await service.publish(user_id=owner_id, review_id=review.id)

    assert second["reply"]["workflow_status"] == "PUBLISHED"
    assert second["reply"]["published_at"] == first["reply"]["published_at"]
    assert client.update_review_reply_calls == 1  # no second write on the repeat call
    assert client.get_review_calls == 1  # short-circuited before any Google call at all


async def test_same_approved_text_observed_on_google_reconciles_as_success(db_session):
    """Simulates a prior successful write this service just doesn't
    locally know about yet (e.g. a previous attempt's response was lost)
    — the pre-publish read alone is enough to reconcile success."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.get_review_queue[review.google_review_resource] = [
        {
            "name": review.google_review_resource,
            "reviewReply": {"comment": "Thank you so much for your kind review!"},
        }
    ]

    outcome = await service.publish(user_id=owner_id, review_id=review.id)

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"
    assert client.update_review_reply_calls == 0


# ----------------------------------------------------------------------
# Conflict (18-20)
# ----------------------------------------------------------------------
async def test_google_has_a_different_reply_is_a_controlled_conflict(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.get_review_queue[review.google_review_resource] = [
        {"name": review.google_review_resource, "reviewReply": {"comment": "A totally different, pre-existing reply"}}
    ]

    with pytest.raises(ConflictException):
        await service.publish(user_id=owner_id, review_id=review.id)


async def test_conflict_never_overwrites_the_existing_google_reply(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.get_review_queue[review.google_review_resource] = [
        {"name": review.google_review_resource, "reviewReply": {"comment": "A totally different, pre-existing reply"}}
    ]

    with pytest.raises(ConflictException):
        await service.publish(user_id=owner_id, review_id=review.id)

    assert client.update_review_reply_calls == 0


async def test_conflict_does_not_mark_published(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.get_review_queue[review.google_review_resource] = [
        {"name": review.google_review_resource, "reviewReply": {"comment": "A totally different, pre-existing reply"}}
    ]

    with pytest.raises(ConflictException):
        await service.publish(user_id=owner_id, review_id=review.id)

    status = await service.get_status(user_id=owner_id, review_id=review.id)
    assert status["reply"]["workflow_status"] == "CONFLICT"


# ----------------------------------------------------------------------
# Auth / error handling (21-28)
# ----------------------------------------------------------------------
async def test_401_on_write_forces_refresh_and_retries_successfully(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.update_review_reply_queue[review.google_review_resource] = [
        GoogleAuthExpiredError("token rejected"),
        {"comment": "Thank you so much for your kind review!"},
    ]

    outcome = await service.publish(user_id=owner_id, review_id=review.id)

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"
    assert client.refresh_calls == 1


async def test_second_401_after_refresh_is_a_controlled_failure(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.update_review_reply_queue[review.google_review_resource] = [
        GoogleAuthExpiredError("token rejected"),
        GoogleAuthExpiredError("still rejected"),
    ]

    with pytest.raises(ExternalServiceException):
        await service.publish(user_id=owner_id, review_id=review.id)

    status = await service.get_status(user_id=owner_id, review_id=review.id)
    assert status["reply"]["workflow_status"] == "PUBLISH_FAILED"


async def test_403_on_write_is_a_controlled_failure(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.update_review_reply_queue[review.google_review_resource] = [GooglePermissionDeniedError("denied")]

    with pytest.raises(ExternalServiceException):
        await service.publish(user_id=owner_id, review_id=review.id)

    status = await service.get_status(user_id=owner_id, review_id=review.id)
    assert status["reply"]["workflow_status"] == "PUBLISH_FAILED"


async def test_404_on_write_is_a_controlled_failure(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.update_review_reply_queue[review.google_review_resource] = [GoogleResourceNotFoundError("gone")]

    with pytest.raises(ExternalServiceException):
        await service.publish(user_id=owner_id, review_id=review.id)

    status = await service.get_status(user_id=owner_id, review_id=review.id)
    assert status["reply"]["workflow_status"] == "PUBLISH_FAILED"


async def test_429_on_write_is_a_controlled_failure_retryable_later(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.update_review_reply_queue[review.google_review_resource] = [GoogleRateLimitedError("rate limited")]

    with pytest.raises(ExternalServiceException):
        await service.publish(user_id=owner_id, review_id=review.id)

    status = await service.get_status(user_id=owner_id, review_id=review.id)
    assert status["reply"]["workflow_status"] == "PUBLISH_FAILED"


async def test_5xx_on_write_triggers_reconciliation_not_blind_retry(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.update_review_reply_queue[review.google_review_resource] = [ExternalServiceException("Google 500")]
    # Reconciliation read (after the ambiguous write failure) finds no reply.
    client.get_review_queue[review.google_review_resource] = [
        {"name": review.google_review_resource},  # first call: pre-publish check
        {"name": review.google_review_resource},  # second call: post-failure reconciliation
    ]

    with pytest.raises(ExternalServiceException):
        await service.publish(user_id=owner_id, review_id=review.id)

    assert client.update_review_reply_calls == 1  # no blind retry of the write
    status = await service.get_status(user_id=owner_id, review_id=review.id)
    assert status["reply"]["workflow_status"] == "PUBLISH_FAILED"


async def test_timeout_on_write_reconciles_as_published_when_google_applied_it(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.update_review_reply_queue[review.google_review_resource] = [
        ExternalServiceException("Google reviews.reply request failed: timed out")
    ]
    client.get_review_queue[review.google_review_resource] = [
        {"name": review.google_review_resource},  # pre-publish: no reply yet
        {  # reconciliation: Google actually applied it before the timeout
            "name": review.google_review_resource,
            "reviewReply": {"comment": "Thank you so much for your kind review!"},
        },
    ]

    outcome = await service.publish(user_id=owner_id, review_id=review.id)

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"


async def test_malformed_success_response_does_not_mark_published(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    # A 200 whose body doesn't confirm the approved text at all.
    client.update_review_reply_queue[review.google_review_resource] = [{"comment": None}]

    with pytest.raises(ExternalServiceException):
        await service.publish(user_id=owner_id, review_id=review.id)

    status = await service.get_status(user_id=owner_id, review_id=review.id)
    assert status["reply"]["workflow_status"] == "PUBLISH_FAILED"


# ----------------------------------------------------------------------
# Policy (29-31)
# ----------------------------------------------------------------------
async def test_policy_violation_response_does_not_mark_published(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.update_review_reply_queue[review.google_review_resource] = [
        {
            "comment": "Thank you so much for your kind review!",
            "reviewReplyState": "REJECTED",
            "policyViolation": {"policyType": "SPAM"},
        }
    ]

    with pytest.raises(ExternalServiceException):
        await service.publish(user_id=owner_id, review_id=review.id)

    status = await service.get_status(user_id=owner_id, review_id=review.id)
    assert status["reply"]["workflow_status"] == "PUBLISH_FAILED"
    assert "policy" in status["reply"]["publish_error"].lower()


async def test_rejected_reviewreplystate_alone_does_not_mark_published(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.update_review_reply_queue[review.google_review_resource] = [
        {"comment": "Thank you so much for your kind review!", "reviewReplyState": "REJECTED"}
    ]

    with pytest.raises(ExternalServiceException):
        await service.publish(user_id=owner_id, review_id=review.id)


async def test_policy_rejection_does_not_modify_the_approved_text(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.update_review_reply_queue[review.google_review_resource] = [
        {"comment": "Thank you so much for your kind review!", "reviewReplyState": "REJECTED", "policyViolation": {}}
    ]

    with pytest.raises(ExternalServiceException):
        await service.publish(user_id=owner_id, review_id=review.id)

    attempt = await GmbReplyGenerationAttemptRepository(db_session).get_current(review.id)
    assert attempt.approved_text == "Thank you so much for your kind review!"


# ----------------------------------------------------------------------
# Concurrency (32-37)
# ----------------------------------------------------------------------
async def test_two_simultaneous_publish_requests_one_gets_conflict(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)

    redis = RedisClient(get_settings().redis_url)
    lock_key = f"gmb-reply-gen:{review.id}"
    held = await redis.acquire_idempotency_lock(lock_key, ttl_seconds=30)
    assert held is True
    try:
        racing_service = _make_service(db_session, client=client, redis=redis)
        with pytest.raises(ConflictException):
            await racing_service.publish(user_id=owner_id, review_id=review.id)
    finally:
        await redis.release_idempotency_lock(lock_key)
    assert client.update_review_reply_calls == 0


async def test_publish_vs_regenerate_regenerate_is_blocked(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    await service.publish(user_id=owner_id, review_id=review.id)

    with pytest.raises(ConflictException):
        await service.generate(user_id=owner_id, review_id=review.id, regenerate=True)


async def test_publish_vs_edit_edit_reverts_workflow_and_blocks_a_stale_publish_retry(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.get_review_queue[review.google_review_resource] = [
        Exception("network down")  # force the pre-publish read to fail -> PUBLISH_FAILED, no write
    ]
    with pytest.raises((ExternalServiceException, Exception)):
        await service.publish(user_id=owner_id, review_id=review.id)

    await service.edit(user_id=owner_id, review_id=review.id, reply_text="Owner changed it after the failure.")
    status = await service.get_status(user_id=owner_id, review_id=review.id)
    assert status["reply"]["workflow_status"] == "EDITED"


async def test_publish_vs_approve_lock_prevents_concurrent_reapproval(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)

    redis = RedisClient(get_settings().redis_url)
    lock_key = f"gmb-reply-gen:{review.id}"
    held = await redis.acquire_idempotency_lock(lock_key, ttl_seconds=30)
    assert held is True
    try:
        racing_service = _make_service(db_session, client=client, redis=redis)
        with pytest.raises(ConflictException):
            await racing_service.approve(user_id=owner_id, review_id=review.id)
    finally:
        await redis.release_idempotency_lock(lock_key)


async def test_publish_vs_review_sync_sync_does_not_destroy_publish_state(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    await service.publish(user_id=owner_id, review_id=review.id)

    review_repo = GmbReviewRepository(db_session)
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    await review_repo.upsert_from_google(
        gmb_location_id=review.gmb_location_id,
        google_review_id=review.google_review_id,
        google_review_resource=review.google_review_resource,
        reviewer_display_name=review.reviewer_display_name,
        reviewer_profile_photo_url=None,
        reviewer_anonymous=False,
        star_rating=review.star_rating,
        comment=review.comment,
        google_create_time=review.google_create_time,
        google_update_time=later,
        google_reply_comment="Thank you so much for your kind review!",
        google_reply_update_time=later,
        google_reply_state="PUBLISHED",
        google_policy_violation=None,
        google_review_reply_url=None,
        last_synced_at=later,
        content_retention_expires_at=later + timedelta(days=30),
    )

    status = await service.get_status(user_id=owner_id, review_id=review.id)
    assert status["reply"]["workflow_status"] == "PUBLISHED"
    assert status["reply"]["published_at"] is not None


async def test_retry_after_unknown_outcome_does_not_double_write(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.update_review_reply_queue[review.google_review_resource] = [
        ExternalServiceException("timed out")
    ]
    client.get_review_queue[review.google_review_resource] = [
        {"name": review.google_review_resource},  # pre-publish check
        {  # reconciliation after the timeout: Google actually applied it
            "name": review.google_review_resource,
            "reviewReply": {"comment": "Thank you so much for your kind review!"},
        },
    ]

    outcome = await service.publish(user_id=owner_id, review_id=review.id)

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"
    assert client.update_review_reply_calls == 1  # the write was attempted exactly once


# ----------------------------------------------------------------------
# Retention (38-40)
# ----------------------------------------------------------------------
async def test_expired_review_cannot_publish(db_session):
    owner_id = uuid.uuid4()
    service, review, _client = await _approved_review(db_session, owner_id)
    review_id = review.id
    from app.models.gmb_review import GmbReview

    await db_session.delete(await db_session.get(GmbReview, review_id))
    await db_session.flush()

    with pytest.raises(NotFoundException):
        await service.publish(user_id=owner_id, review_id=review_id)


async def test_publishing_does_not_extend_review_content_retention(db_session):
    owner_id = uuid.uuid4()
    service, review, _client = await _approved_review(db_session, owner_id)
    original_expiry = review.content_retention_expires_at

    await service.publish(user_id=owner_id, review_id=review.id)

    from app.models.gmb_review import GmbReview

    reloaded = await db_session.get(GmbReview, review.id)
    assert reloaded.content_retention_expires_at == original_expiry


async def test_publishing_does_not_affect_the_oauth_connection(db_session):
    owner_id = uuid.uuid4()
    service, review, _client = await _approved_review(db_session, owner_id)

    await service.publish(user_id=owner_id, review_id=review.id)

    from app.models.gmb_account import GmbAccount
    from app.models.gmb_location import GmbLocation

    location = await db_session.get(GmbLocation, review.gmb_location_id)
    account = await db_session.get(GmbAccount, location.gmb_account_id)
    assert account.connected is True


# ----------------------------------------------------------------------
# Security (41-44)
# ----------------------------------------------------------------------
async def test_publish_outcome_never_carries_a_token(db_session):
    owner_id = uuid.uuid4()
    service, review, client = await _approved_review(db_session, owner_id)
    client.access_token = "super-secret-token-value"

    outcome = await service.publish(user_id=owner_id, review_id=review.id)

    assert "super-secret-token-value" not in str(outcome)


async def test_publish_error_message_never_carries_raw_google_response(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    huge_payload_marker = "x" * 5000
    client.update_review_reply_queue[review.google_review_resource] = [
        ExternalServiceException(f"Google reviews.list failed (500): {huge_payload_marker}")
    ]
    client.get_review_queue[review.google_review_resource] = [
        {"name": review.google_review_resource},
        {"name": review.google_review_resource},
    ]

    with pytest.raises(ExternalServiceException):
        await service.publish(user_id=owner_id, review_id=review.id)

    status = await service.get_status(user_id=owner_id, review_id=review.id)
    assert len(status["reply"]["publish_error"]) < 1500  # truncated, not a raw multi-KB dump


async def test_cross_user_review_cannot_be_published(db_session):
    owner_id = uuid.uuid4()
    service, review, _client = await _approved_review(db_session, owner_id)
    intruder_id = uuid.uuid4()

    with pytest.raises(NotFoundException):
        await service.publish(user_id=intruder_id, review_id=review.id)


async def test_publish_does_not_accept_an_arbitrary_comment_argument(db_session):
    """Static confirmation that `publish()` has no parameter through
    which arbitrary text could be injected — see also
    `test_publish_endpoint_service_method_takes_no_free_text_parameter`."""
    import inspect

    assert "comment" not in inspect.signature(GmbReplyGenerationService.publish).parameters
    assert "text" not in inspect.signature(GmbReplyGenerationService.publish).parameters


# ----------------------------------------------------------------------
# GMB-I3-PHASE-2: approve() state enforcement for the three states only
# reachable via `publish()` — PUBLISHED, PUBLISH_FAILED, CONFLICT. See
# `test_gmb_reply_generation_service.py` for GENERATED/EDITED/APPROVED
# coverage of the same `_APPROVABLE_WORKFLOW_STATES` gate.
# ----------------------------------------------------------------------
async def test_approve_from_published_is_rejected_and_unchanged(db_session):
    owner_id = uuid.uuid4()
    service, review, client = await _published_reply(db_session, owner_id)
    before = await service.get_status(user_id=owner_id, review_id=review.id)
    # `_published_reply` already drove one real publish (one `get_review`
    # reconciliation read + one `update_review_reply` write) — captured
    # AFTER setup, so these track only what the rejected approve itself does.
    get_calls_before = client.get_review_calls
    update_calls_before = client.update_review_reply_calls

    with pytest.raises(ConflictException) as exc_info:
        await service.approve(user_id=owner_id, review_id=review.id)

    assert str(exc_info.value) == _APPROVE_ALREADY_PAST_DRAFT_MESSAGE
    after = await service.get_status(user_id=owner_id, review_id=review.id)
    assert after["reply"]["workflow_status"] == "PUBLISHED"
    assert after["reply"]["approved_at"] == before["reply"]["approved_at"]
    assert after["reply"]["approved_by"] == before["reply"]["approved_by"]
    assert after["reply"]["published_at"] == before["reply"]["published_at"]
    assert after["reply"]["reply_text"] == before["reply"]["reply_text"]
    # Zero ADDITIONAL Google calls from the rejected approve itself.
    assert client.update_review_reply_calls == update_calls_before
    assert client.get_review_calls == get_calls_before


async def test_approve_from_publish_failed_is_rejected_and_unchanged(db_session):
    owner_id = uuid.uuid4()
    service, review, client = await _publish_failed_reply(db_session, owner_id)
    before = await service.get_status(user_id=owner_id, review_id=review.id)
    # `_publish_failed_reply` already drove one `get_review` reconciliation
    # read as part of the definitive-failure publish attempt.
    get_calls_before = client.get_review_calls

    with pytest.raises(ConflictException) as exc_info:
        await service.approve(user_id=owner_id, review_id=review.id)

    assert str(exc_info.value) == _APPROVE_ALREADY_PAST_DRAFT_MESSAGE
    after = await service.get_status(user_id=owner_id, review_id=review.id)
    assert after["reply"]["workflow_status"] == "PUBLISH_FAILED"
    assert after["reply"]["publish_error"] == before["reply"]["publish_error"]
    assert after["reply"]["approved_at"] == before["reply"]["approved_at"]
    assert client.get_review_calls == get_calls_before  # no ADDITIONAL Google call from the rejected approve


async def test_approve_from_conflict_is_rejected_with_the_existing_conflict_guidance(db_session):
    owner_id = uuid.uuid4()
    service, review, client = await _conflict_reply(db_session, owner_id)
    before = await service.get_status(user_id=owner_id, review_id=review.id)
    get_calls_before = client.get_review_calls

    with pytest.raises(ConflictException) as exc_info:
        await service.approve(user_id=owner_id, review_id=review.id)

    # Distinct from the generic already-past-draft message — this is the
    # SAME wording `_mark_conflict` already uses (single source of truth,
    # `_REPLY_CONFLICT_MESSAGE`), not a new error code.
    assert str(exc_info.value) == _REPLY_CONFLICT_MESSAGE
    assert str(exc_info.value) != _APPROVE_ALREADY_PAST_DRAFT_MESSAGE
    after = await service.get_status(user_id=owner_id, review_id=review.id)
    assert after["reply"]["workflow_status"] == "CONFLICT"
    assert after["reply"]["publish_error"] == before["reply"]["publish_error"]
    assert after["reply"]["approved_at"] == before["reply"]["approved_at"]
    # The rejected approve performed no Google call of its own (the
    # CONFLICT-arranging publish() above is the only prior read).
    assert client.get_review_calls == get_calls_before
    assert client.update_review_reply_calls == 0


async def test_safety_rejected_approve_never_reaches_any_downstream_operation(db_session):
    """Even though `approve()` itself never calls Google today, prove the
    state check runs FIRST — before the lock's own critical-section body,
    before any effective-text computation, before any `save`/`commit` —
    by asserting the ENTIRE `reply` snapshot is byte-identical before and
    after the rejected call, across all three publish-reachable invalid
    states, plus zero Google calls in every case. A future regression that
    moved the state check to run AFTER some part of the mutation logic
    would fail this test even if it never got as far as an actual Google
    call."""
    for state_helper in (_published_reply, _publish_failed_reply, _conflict_reply):
        owner_id = uuid.uuid4()
        service, review, client = await state_helper(db_session, owner_id)
        before = await service.get_status(user_id=owner_id, review_id=review.id)
        get_calls_before = client.get_review_calls
        update_calls_before = client.update_review_reply_calls

        with pytest.raises(ConflictException):
            await service.approve(user_id=owner_id, review_id=review.id)

        after = await service.get_status(user_id=owner_id, review_id=review.id)
        assert after == before, f"{state_helper.__name__}: rejected approve mutated the reply snapshot"
        assert client.get_review_calls == get_calls_before, f"{state_helper.__name__}: leaked a get_review call"
        assert client.update_review_reply_calls == update_calls_before, f"{state_helper.__name__}: leaked a write"


async def test_stale_client_approve_after_concurrent_publish_is_rejected(db_session):
    """Two independent `GmbReplyGenerationService` instances stand in for
    two browser tabs on the same review — neither shares any in-process
    state, only the same underlying (rollback) `db_session`. 'Tab A'
    drives the reply to `PUBLISHED`; 'Tab B' — which never re-fetched
    after Tab A's action, exactly like a stale second tab or a direct API
    caller believing the reply is still `GENERATED`/`EDITED` — then sends
    `approve()` and must be rejected based on the CURRENT persisted state,
    not whatever Tab B last knew."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    _location, review = await _enabled_location_with_review(db_session, owner_id, client=client)
    tab_a = _make_service(db_session, client=client)
    tab_b = _make_service(db_session, client=client)  # a second, independent service instance

    # Tab A: the normal flow, all the way to a real publish.
    await tab_a.generate(user_id=owner_id, review_id=review.id, regenerate=False)
    await tab_a.approve(user_id=owner_id, review_id=review.id)
    await tab_a.publish(user_id=owner_id, review_id=review.id)

    # Tab B never saw any of that — it still believes (from whenever it
    # last loaded) that the reply is approvable, and sends approve() blind.
    with pytest.raises(ConflictException) as exc_info:
        await tab_b.approve(user_id=owner_id, review_id=review.id)
    assert str(exc_info.value) == _APPROVE_ALREADY_PAST_DRAFT_MESSAGE

    status = await tab_a.get_status(user_id=owner_id, review_id=review.id)
    assert status["reply"]["workflow_status"] == "PUBLISHED"  # Tab B's rejected call changed nothing
    assert client.update_review_reply_calls == 1  # Tab A's one publish only — Tab B wrote nothing
