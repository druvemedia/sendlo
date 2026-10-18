"""Service-layer tests for `GmbPostPublishingService` (GMB-6) — Google
Business Profile Local Posts owner edit/approve/publish workflow. Run
against the real migrated `gmb` schema via the rollback `db_session`
fixture, with `FakeGoogleBusinessProfileClient` standing in for Google
(never a real Google server). Real Redis is used for the concurrency-lock
tests, a fresh `RedisClient` per test, never the app's shared singleton.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import get_settings
from app.models.enums import GmbPostType
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_post_generation_attempt_repository import (
    GmbPostGenerationAttemptRepository,
)
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.ai.post_input import GMBPostGenerationInput, GMBPostGenerationResult
from app.services.gmb_post_generation_service import GmbPostGenerationService
from app.services.gmb_post_publishing_service import (
    GmbPostPublishingService,
    _APPROVE_ALREADY_PAST_DRAFT_MESSAGE,
    _PUBLISH_UNKNOWN_MESSAGE,
)
from app.services.google_client import (
    GoogleAuthExpiredError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
)
from app.services.location_service import LocationService
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.exceptions import ConflictException, ExternalServiceException, NotFoundException, ValidationException
from sendlo_shared.redis import RedisClient
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio

_APPROVED_BODY = "Thank you for visiting us this week!"


class _FixedTextGenerator:
    async def generate(self, inputs: GMBPostGenerationInput) -> GMBPostGenerationResult:  # noqa: ARG002
        return GMBPostGenerationResult(
            title="Weekly update", body=_APPROVED_BODY, cta_text="Learn more",
            provider="fake", model="fake-1", prompt_tokens=1, completion_tokens=1,
        )


async def _enabled_location(db_session, user_id, *, client: FakeGoogleBusinessProfileClient):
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
    return await location_service.enable_location(user_id=user_id, location_id=locations[0].id)


def _make_generation_service(db, *, generator=None) -> GmbPostGenerationService:
    return GmbPostGenerationService(
        db=db,
        settings=get_settings(),
        location_repo=GmbLocationRepository(db),
        context_repo=BusinessContextRepository(db),
        attempt_repo=GmbPostGenerationAttemptRepository(db),
        generator=generator or _FixedTextGenerator(),
    )


def _make_publishing_service(db, *, client: FakeGoogleBusinessProfileClient, redis=None) -> GmbPostPublishingService:
    oauth_service = GmbOAuthService(
        settings=get_settings(),
        oauth_state_repo=OAuthStateRepository(db),
        gmb_account_repo=GmbAccountRepository(db),
        google_client=client,
    )
    return GmbPostPublishingService(
        db=db,
        settings=get_settings(),
        redis_client=redis or RedisClient(get_settings().redis_url),
        location_repo=GmbLocationRepository(db),
        context_repo=BusinessContextRepository(db),
        account_repo=GmbAccountRepository(db),
        attempt_repo=GmbPostGenerationAttemptRepository(db),
        oauth_service=oauth_service,
        google_client=client,
    )


async def _approved_post(db_session, owner_id, *, client: FakeGoogleBusinessProfileClient | None = None, post_type=GmbPostType.UPDATE):
    client = client or FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    gen_service = _make_generation_service(db_session)
    kwargs = dict(topic=None, details=None, cta_text=None, offer_details=None, event_details=None)
    if post_type is GmbPostType.OFFER:
        kwargs["offer_details"] = "20% off this week"
    if post_type is GmbPostType.EVENT:
        kwargs["event_details"] = "Grand opening celebration"
    post = await gen_service.generate(user_id=owner_id, location_id=location.id, post_type=post_type, **kwargs)
    pub_service = _make_publishing_service(db_session, client=client)
    await pub_service.approve(user_id=owner_id, post_id=post.id)
    return pub_service, post, client


async def _published_post(db_session, owner_id, *, client: FakeGoogleBusinessProfileClient | None = None):
    """A post that has gone all the way to `PUBLISHED` — a real resource id
    is persisted (see `_mark_published`'s precondition: it only runs after
    `name` was obtained from Google)."""
    client = client or FakeGoogleBusinessProfileClient()
    pub_service, post, client = await _approved_post(db_session, owner_id, client=client)
    published = await pub_service.publish(user_id=owner_id, post_id=post.id)
    return pub_service, published, client


async def _publish_failed_post(db_session, owner_id, *, client: FakeGoogleBusinessProfileClient | None = None):
    """A post whose publish attempt DEFINITIVELY failed (no resource id —
    Google rejected the request outright, same shape as
    `test_403_is_a_controlled_failure`)."""
    client = client or FakeGoogleBusinessProfileClient()
    pub_service, post, client = await _approved_post(db_session, owner_id, client=client)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [GooglePermissionDeniedError("unverified")]
    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_FAILED"  # sanity: the helper built what it claims to
    return pub_service, reloaded, client


async def _publish_unknown_post(db_session, owner_id, *, client: FakeGoogleBusinessProfileClient | None = None):
    """A post whose publish attempt had an AMBIGUOUS outcome — no resource
    id was ever obtained (same shape as
    `test_unknown_create_outcome_is_reconciled_safely`). This is the exact
    precondition the confirmed vulnerability starts from."""
    client = client or FakeGoogleBusinessProfileClient()
    pub_service, post, client = await _approved_post(db_session, owner_id, client=client)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [
        ExternalServiceException("Google localPosts.create failed: timed out")
    ]
    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_UNKNOWN"  # sanity: the helper built what it claims to
    assert reloaded.google_post_resource_id is None
    return pub_service, reloaded, client


# ----------------------------------------------------------------------
# Post workflow (1-10)
# ----------------------------------------------------------------------
async def test_owner_can_edit_generated_post(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    post = await _make_generation_service(db_session).generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    pub_service = _make_publishing_service(db_session, client=client)

    edited = await pub_service.edit(user_id=owner_id, post_id=post.id, title="New title", body="Edited body text.", cta_text="Call now")

    assert edited.workflow_status == "EDITED"
    assert edited.edited_body == "Edited body text."


async def test_owner_can_approve_post(db_session):
    owner_id = uuid.uuid4()
    _pub_service, post, _client = await _approved_post(db_session, owner_id)

    assert post.workflow_status == "APPROVED"
    assert post.approved_body == _APPROVED_BODY


async def test_only_approved_post_can_publish(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, client = await _approved_post(db_session, owner_id)

    published = await pub_service.publish(user_id=owner_id, post_id=post.id)

    assert published.workflow_status == "PUBLISHED"
    assert client.create_local_post_calls == 1


async def test_non_owner_cannot_edit(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    post = await _make_generation_service(db_session).generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    pub_service = _make_publishing_service(db_session, client=client)

    with pytest.raises(NotFoundException):
        await pub_service.edit(user_id=uuid.uuid4(), post_id=post.id, title=None, body="hijack", cta_text=None)


async def test_non_owner_cannot_approve(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    post = await _make_generation_service(db_session).generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    pub_service = _make_publishing_service(db_session, client=client)

    with pytest.raises(NotFoundException):
        await pub_service.approve(user_id=uuid.uuid4(), post_id=post.id)


async def test_non_owner_cannot_publish(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, _client = await _approved_post(db_session, owner_id)

    with pytest.raises(NotFoundException):
        await pub_service.publish(user_id=uuid.uuid4(), post_id=post.id)


async def test_generated_only_post_cannot_publish(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    post = await _make_generation_service(db_session).generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    pub_service = _make_publishing_service(db_session, client=client)

    with pytest.raises(ConflictException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    assert client.create_local_post_calls == 0


async def test_edited_only_post_cannot_publish(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    post = await _make_generation_service(db_session).generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    pub_service = _make_publishing_service(db_session, client=client)
    await pub_service.edit(user_id=owner_id, post_id=post.id, title=None, body="Edited but not approved.", cta_text=None)

    with pytest.raises(ConflictException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    assert client.create_local_post_calls == 0


async def test_approved_structured_payload_is_frozen(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    post = await _make_generation_service(db_session).generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    pub_service = _make_publishing_service(db_session, client=client)
    await pub_service.edit(user_id=owner_id, post_id=post.id, title="Frozen title", body="Frozen body.", cta_text="Frozen CTA")
    approved = await pub_service.approve(user_id=owner_id, post_id=post.id)

    assert approved.approved_title == "Frozen title"
    assert approved.approved_body == "Frozen body."
    assert approved.approved_cta_text == "Frozen CTA"

    # A later edit must not silently change what was already approved.
    await pub_service.edit(user_id=owner_id, post_id=post.id, title="Changed", body="Changed body.", cta_text=None)
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.approved_body == "Frozen body."


# ----------------------------------------------------------------------
# Post types (11-20)
# ----------------------------------------------------------------------
async def test_update_post_publishes_with_standard_topic_type(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, client = await _approved_post(db_session, owner_id, post_type=GmbPostType.UPDATE)

    await pub_service.publish(user_id=owner_id, post_id=post.id)

    location_resource, payload = client.create_local_post_call_log[-1]
    assert payload["topicType"] == "STANDARD"
    assert payload["summary"] == _APPROVED_BODY
    assert "event" not in payload
    assert "offer" not in payload
    assert "callToAction" not in payload


async def test_offer_post_publish_is_rejected(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, client = await _approved_post(db_session, owner_id, post_type=GmbPostType.OFFER)

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    assert client.create_local_post_calls == 0
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_FAILED"


async def test_event_post_publish_is_rejected(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, client = await _approved_post(db_session, owner_id, post_type=GmbPostType.EVENT)

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    assert client.create_local_post_calls == 0


async def test_offer_rejection_never_fabricates_offer_data(db_session):
    """GMB-6 FIX-A: OFFER's Google requirement is a structured `offer`
    object (couponCode/redeemOnlineUrl/termsConditions) — NOT the
    `LocalPostEvent.schedule` EVENT requires (corrected from an earlier,
    inaccurate claim that both shared the identical requirement)."""
    owner_id = uuid.uuid4()
    pub_service, post, client = await _approved_post(db_session, owner_id, post_type=GmbPostType.OFFER)

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)

    assert client.create_local_post_call_log == []  # no request was ever built, let alone sent


async def test_event_rejection_never_fabricates_a_schedule(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, client = await _approved_post(db_session, owner_id, post_type=GmbPostType.EVENT)

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)

    assert client.create_local_post_call_log == []


async def test_no_call_to_action_is_sent_since_no_action_type_is_captured(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, client = await _approved_post(db_session, owner_id, post_type=GmbPostType.UPDATE)

    await pub_service.publish(user_id=owner_id, post_id=post.id)

    _location_resource, payload = client.create_local_post_call_log[-1]
    assert "callToAction" not in payload


async def test_no_media_field_is_sent(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, client = await _approved_post(db_session, owner_id, post_type=GmbPostType.UPDATE)

    await pub_service.publish(user_id=owner_id, post_id=post.id)

    _location_resource, payload = client.create_local_post_call_log[-1]
    assert "media" not in payload


async def test_publish_error_names_the_missing_offer_details(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, _client = await _approved_post(db_session, owner_id, post_type=GmbPostType.OFFER)

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)

    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert "not currently supported" in reloaded.publish_error


async def test_edited_body_empty_is_rejected(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    post = await _make_generation_service(db_session).generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    pub_service = _make_publishing_service(db_session, client=client)

    with pytest.raises(ValidationException):
        await pub_service.edit(user_id=owner_id, post_id=post.id, title=None, body="   ", cta_text=None)


async def test_edited_cta_with_control_characters_is_rejected(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    post = await _make_generation_service(db_session).generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    pub_service = _make_publishing_service(db_session, client=client)

    with pytest.raises(ValidationException):
        await pub_service.edit(user_id=owner_id, post_id=post.id, title=None, body="Fine body text.", cta_text="Call\x00now")


# ----------------------------------------------------------------------
# Idempotency (33-37)
# ----------------------------------------------------------------------
async def test_persisted_google_post_id_reconciles_and_short_circuits(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _client = await _approved_post(db_session, owner_id, client=client)
    resource = f"{(await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)).google_location_resource}/localPosts/existing-1"

    # Simulate a prior PUBLISH_FAILED attempt that DID get a resource id.
    post.google_post_resource_id = resource
    post.workflow_status = "PUBLISH_FAILED"
    await db_session.flush()
    client.get_local_post_queue[resource] = [{"name": resource, "summary": _APPROVED_BODY, "state": "LIVE"}]

    published = await pub_service.publish(user_id=owner_id, post_id=post.id)

    assert published.workflow_status == "PUBLISHED"
    assert client.create_local_post_calls == 0  # no new post created


async def test_already_published_post_short_circuits(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, client = await _approved_post(db_session, owner_id)
    first = await pub_service.publish(user_id=owner_id, post_id=post.id)

    second = await pub_service.publish(user_id=owner_id, post_id=post.id)

    assert second.workflow_status == "PUBLISHED"
    assert second.published_at == first.published_at
    assert client.create_local_post_calls == 1
    assert client.get_local_post_calls == 0


async def test_unknown_create_outcome_is_reconciled_safely(db_session):
    """GMB-6 FIX-A: an ambiguous create failure (no resource id, no
    definitive rejection) is recorded as `PUBLISH_UNKNOWN`, NOT
    `PUBLISH_FAILED` — the latter would make it retryable via the normal
    publish endpoint, risking a duplicate Google post."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _client = await _approved_post(db_session, owner_id, client=client)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [
        ExternalServiceException("Google localPosts.create failed: timed out")
    ]

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)

    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_UNKNOWN"
    assert reloaded.google_post_resource_id is None  # never fabricated
    assert client.get_local_post_calls == 0  # no list/search-based matching attempted


async def test_no_blind_duplicate_creation_on_retry_after_unknown_outcome(db_session):
    """GMB-6 FIX-A primary duplicate-prevention invariant: a `PUBLISH_
    UNKNOWN` attempt must NOT be publishable by the normal endpoint at
    all — the owner's next click on Publish must be rejected outright,
    never silently issue a second `create_local_post` call."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _client = await _approved_post(db_session, owner_id, client=client)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [
        ExternalServiceException("timed out")
    ]
    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    assert client.create_local_post_calls == 1
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_UNKNOWN"

    # The owner's next click on Publish must be flatly rejected — never a
    # second create call, never a silent duplicate.
    with pytest.raises(ConflictException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    assert client.create_local_post_calls == 1

    # The only sanctioned recovery: an explicit edit, which clears the
    # (nonexistent) resource id and moves the row back to EDITED, then a
    # fresh approve + publish creates exactly one new post.
    await pub_service.edit(user_id=owner_id, post_id=post.id, title=None, body="Revised after manual verification.", cta_text=None)
    await pub_service.approve(user_id=owner_id, post_id=post.id)
    recovered = await pub_service.publish(user_id=owner_id, post_id=post.id)
    assert recovered.workflow_status == "PUBLISHED"
    assert client.create_local_post_calls == 2


async def test_materially_different_persisted_post_produces_controlled_failure(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _client = await _approved_post(db_session, owner_id, client=client)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    resource = f"{location.google_location_resource}/localPosts/existing-1"
    post.google_post_resource_id = resource
    post.workflow_status = "PUBLISH_FAILED"
    await db_session.flush()
    client.get_local_post_queue[resource] = [{"name": resource, "summary": "A completely different post", "state": "LIVE"}]

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)

    assert client.create_local_post_calls == 0  # never silently created a duplicate
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_FAILED"


# ----------------------------------------------------------------------
# Google client / auth (21-32)
# ----------------------------------------------------------------------
async def test_401_forces_refresh_and_retries_successfully(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _client = await _approved_post(db_session, owner_id, client=client)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [
        GoogleAuthExpiredError("token rejected"),
        {"name": f"{location.google_location_resource}/localPosts/x", "summary": _APPROVED_BODY, "state": "LIVE"},
    ]

    published = await pub_service.publish(user_id=owner_id, post_id=post.id)

    assert published.workflow_status == "PUBLISHED"
    assert client.refresh_calls == 1


async def test_second_401_is_a_definitive_controlled_failure(db_session):
    """GMB-6 FIX-A: a 401 that still fails after exactly one refresh+retry
    is DEFINITIVE, not ambiguous — `PUBLISH_FAILED`, retryable."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _client = await _approved_post(db_session, owner_id, client=client)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [
        GoogleAuthExpiredError("token rejected"),
        GoogleAuthExpiredError("still rejected"),
    ]

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_FAILED"


async def test_403_is_a_controlled_failure(db_session):
    """GMB-6 FIX-A: a definitive 403 is `PUBLISH_FAILED` (never
    `PUBLISH_UNKNOWN`) and follows the existing retry semantics — the
    normal publish endpoint may retry it."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _client = await _approved_post(db_session, owner_id, client=client)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [
        GooglePermissionDeniedError("unverified"),
        {"name": f"{location.google_location_resource}/localPosts/x", "summary": _APPROVED_BODY, "state": "LIVE"},
    ]

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_FAILED"

    # Definitive failures follow existing retry semantics — the normal
    # publish endpoint accepts a retry (unlike PUBLISH_UNKNOWN).
    retried = await pub_service.publish(user_id=owner_id, post_id=post.id)
    assert retried.workflow_status == "PUBLISHED"
    assert client.create_local_post_calls == 2


async def test_404_is_a_controlled_failure(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _client = await _approved_post(db_session, owner_id, client=client)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [GoogleResourceNotFoundError("gone")]

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)


async def test_429_is_a_controlled_failure(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _client = await _approved_post(db_session, owner_id, client=client)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [GoogleRateLimitedError("rate limited")]

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)


async def test_5xx_is_ambiguous_and_becomes_publish_unknown_not_a_blind_retry(db_session):
    """GMB-6 FIX-A: an unclassified 5xx from the CREATE call is genuinely
    ambiguous (Google's own server may have applied the write before
    erroring) — `PUBLISH_UNKNOWN`, never a blind immediate retry."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _client = await _approved_post(db_session, owner_id, client=client)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [ExternalServiceException("Google 500")]

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    assert client.create_local_post_calls == 1
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_UNKNOWN"


async def test_malformed_success_response_does_not_mark_published(db_session):
    """GMB-6 FIX-A: a 200-shaped response with no `name` at all is the
    "malformed success response where Google may have accepted the
    create" case — ambiguous (`PUBLISH_UNKNOWN`), not a definitive
    `PUBLISH_FAILED`, since there is no way to rule out a real post having
    been created without any resource id to reference it."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _client = await _approved_post(db_session, owner_id, client=client)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [{"summary": None}]  # no `name`, no confirmed summary

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_UNKNOWN"
    assert reloaded.google_post_resource_id is None


# ----------------------------------------------------------------------
# Policy / failure (38-42)
# ----------------------------------------------------------------------
async def test_google_policy_rejection_does_not_mark_published(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _client = await _approved_post(db_session, owner_id, client=client)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [
        {"name": f"{location.google_location_resource}/localPosts/x", "summary": _APPROVED_BODY, "state": "REJECTED"}
    ]

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_FAILED"


async def test_invalid_field_rejection_does_not_mark_published(db_session):
    """GMB-6 FIX-A test item #7: a definitive validation failure remains
    `PUBLISH_FAILED`, never `PUBLISH_UNKNOWN`."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _client = await _approved_post(db_session, owner_id, client=client)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [GooglePermissionDeniedError("invalid field: summary")]

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_FAILED"


async def test_location_not_verified_rejection_does_not_mark_published(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _client = await _approved_post(db_session, owner_id, client=client)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [
        GooglePermissionDeniedError("location is not verified")
    ]

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)


async def test_timeout_is_ambiguous_and_becomes_publish_unknown(db_session):
    """GMB-6 FIX-A: a timeout on CREATE is the textbook ambiguous case —
    Google may have accepted the write before the connection dropped."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _client = await _approved_post(db_session, owner_id, client=client)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [
        ExternalServiceException("Google localPosts.create failed: connect timed out")
    ]

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_UNKNOWN"


async def test_connection_failure_is_ambiguous_and_becomes_publish_unknown(db_session):
    """GMB-6 FIX-A: a network disconnect after the write was sent is
    genuinely ambiguous — the request may have reached Google."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _client = await _approved_post(db_session, owner_id, client=client)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [
        ExternalServiceException("Google localPosts.create failed: connection refused")
    ]

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_UNKNOWN"


# ----------------------------------------------------------------------
# Concurrency (43-47)
# ----------------------------------------------------------------------
async def test_two_simultaneous_publish_requests_one_gets_conflict(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _client = await _approved_post(db_session, owner_id, client=client)

    redis = RedisClient(get_settings().redis_url)
    lock_key = f"gmb-post-publish:{post.id}"
    held = await redis.acquire_idempotency_lock(lock_key, ttl_seconds=30)
    assert held is True
    try:
        racing_service = _make_publishing_service(db_session, client=client, redis=redis)
        with pytest.raises(ConflictException):
            await racing_service.publish(user_id=owner_id, post_id=post.id)
    finally:
        await redis.release_idempotency_lock(lock_key)
    assert client.create_local_post_calls == 0


async def test_publish_vs_edit_lock_prevents_concurrent_mutation(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _client = await _approved_post(db_session, owner_id, client=client)

    redis = RedisClient(get_settings().redis_url)
    lock_key = f"gmb-post-publish:{post.id}"
    held = await redis.acquire_idempotency_lock(lock_key, ttl_seconds=30)
    assert held is True
    try:
        racing_service = _make_publishing_service(db_session, client=client, redis=redis)
        with pytest.raises(ConflictException):
            await racing_service.edit(user_id=owner_id, post_id=post.id, title=None, body="Racing edit", cta_text=None)
    finally:
        await redis.release_idempotency_lock(lock_key)


async def test_publish_vs_approve_lock_prevents_concurrent_reapproval(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _client = await _approved_post(db_session, owner_id, client=client)

    redis = RedisClient(get_settings().redis_url)
    lock_key = f"gmb-post-publish:{post.id}"
    held = await redis.acquire_idempotency_lock(lock_key, ttl_seconds=30)
    assert held is True
    try:
        racing_service = _make_publishing_service(db_session, client=client, redis=redis)
        with pytest.raises(ConflictException):
            await racing_service.approve(user_id=owner_id, post_id=post.id)
    finally:
        await redis.release_idempotency_lock(lock_key)


async def test_publish_vs_regenerate_independent_rows_do_not_interfere(db_session):
    """A post has no `is_current`/regenerate-in-place concept — a NEW
    generation call is always an independent row, so it cannot race THIS
    post's own publish lock at all (see the service module's docstring)."""
    owner_id = uuid.uuid4()
    pub_service, post, client = await _approved_post(db_session, owner_id)

    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    gen_service = _make_generation_service(db_session)
    new_post = await gen_service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    assert new_post.id != post.id

    published = await pub_service.publish(user_id=owner_id, post_id=post.id)
    assert published.workflow_status == "PUBLISHED"


async def test_process_retry_state_remains_deterministic(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, client = await _approved_post(db_session, owner_id)
    first = await pub_service.publish(user_id=owner_id, post_id=post.id)
    second = await pub_service.publish(user_id=owner_id, post_id=post.id)
    third = await pub_service.publish(user_id=owner_id, post_id=post.id)

    assert first.workflow_status == second.workflow_status == third.workflow_status == "PUBLISHED"
    assert client.create_local_post_calls == 1


# ----------------------------------------------------------------------
# Retention (48-51)
# ----------------------------------------------------------------------
async def test_expired_location_cannot_publish(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, client = await _approved_post(db_session, owner_id)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    location.google_content_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await db_session.flush()

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    assert client.create_local_post_calls == 0


async def test_publish_does_not_extend_google_content_retention(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, _client = await _approved_post(db_session, owner_id)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    original_expiry = location.google_content_expires_at

    await pub_service.publish(user_id=owner_id, post_id=post.id)

    reloaded_location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    assert reloaded_location.google_content_expires_at == original_expiry


async def test_google_post_resource_id_follows_retention_lifecycle(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, _client = await _approved_post(db_session, owner_id)
    published = await pub_service.publish(user_id=owner_id, post_id=post.id)
    assert published.google_post_content_expires_at is not None

    # Force expiry and confirm opportunistic clearing on the next read.
    published.google_post_content_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await db_session.flush()

    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(
        post_id=post.id, user_id=owner_id, now=datetime.now(timezone.utc)
    )
    assert reloaded.google_post_resource_id is None


async def test_oauth_connection_survives_post_retention(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, _client = await _approved_post(db_session, owner_id)
    published = await pub_service.publish(user_id=owner_id, post_id=post.id)
    published.google_post_content_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await db_session.flush()
    await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(
        post_id=post.id, user_id=owner_id, now=datetime.now(timezone.utc)
    )

    from app.models.gmb_account import GmbAccount

    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    account = await db_session.get(GmbAccount, location.gmb_account_id)
    assert account.connected is True


# ----------------------------------------------------------------------
# Security (52-55)
# ----------------------------------------------------------------------
async def test_publish_outcome_never_carries_a_token(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, client = await _approved_post(db_session, owner_id)
    client.access_token = "super-secret-token-value"

    published = await pub_service.publish(user_id=owner_id, post_id=post.id)

    assert "super-secret-token-value" not in str(vars(published))


async def test_publish_error_never_carries_raw_google_response(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _client = await _approved_post(db_session, owner_id, client=client)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    huge_marker = "x" * 5000
    client.create_local_post_queue[location.google_location_resource] = [
        ExternalServiceException(f"Google localPosts.create failed (500): {huge_marker}")
    ]

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert len(reloaded.publish_error) < 1500


async def test_cross_user_post_cannot_be_published(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, _client = await _approved_post(db_session, owner_id)
    intruder_id = uuid.uuid4()

    with pytest.raises(NotFoundException):
        await pub_service.publish(user_id=intruder_id, post_id=post.id)


async def test_publish_has_no_free_text_parameter(db_session):
    import inspect

    params = inspect.signature(GmbPostPublishingService.publish).parameters
    assert set(params) - {"self"} == {"user_id", "post_id"}


# ----------------------------------------------------------------------
# GMB-8: structured callToAction (OWNER-INPUT-ONLY).
# ----------------------------------------------------------------------
async def test_edit_persists_structured_cta(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    post = await _make_generation_service(db_session).generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    pub_service = _make_publishing_service(db_session, client=client)

    edited = await pub_service.edit(
        user_id=owner_id, post_id=post.id, title=None, body="Book your table today.",
        cta_text="Book now", cta_action_type="BOOK", cta_url="https://example.com/book",
    )

    assert edited.edited_cta_action_type == "BOOK"
    assert edited.edited_cta_url == "https://example.com/book"
    assert edited.edited_cta_text == "Book now"  # independent of the structured pair


async def test_edit_with_null_clears_structured_cta(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    post = await _make_generation_service(db_session).generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    pub_service = _make_publishing_service(db_session, client=client)
    await pub_service.edit(
        user_id=owner_id, post_id=post.id, title=None, body="Book your table today.",
        cta_text="Book now", cta_action_type="BOOK", cta_url="https://example.com/book",
    )

    cleared = await pub_service.edit(
        user_id=owner_id, post_id=post.id, title=None, body="No CTA this time.", cta_text=None,
    )

    assert cleared.edited_cta_action_type is None
    assert cleared.edited_cta_url is None


async def test_approve_freezes_exact_structured_cta(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    post = await _make_generation_service(db_session).generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    pub_service = _make_publishing_service(db_session, client=client)
    await pub_service.edit(
        user_id=owner_id, post_id=post.id, title=None, body="Order online today.",
        cta_text="Order now", cta_action_type="ORDER", cta_url="https://example.com/order",
    )

    approved = await pub_service.approve(user_id=owner_id, post_id=post.id)

    assert approved.approved_cta_action_type == "ORDER"
    assert approved.approved_cta_url == "https://example.com/order"


async def test_later_edit_does_not_mutate_approved_structured_cta(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    post = await _make_generation_service(db_session).generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    pub_service = _make_publishing_service(db_session, client=client)
    await pub_service.edit(
        user_id=owner_id, post_id=post.id, title=None, body="Order online today.",
        cta_text="Order now", cta_action_type="ORDER", cta_url="https://example.com/order",
    )
    await pub_service.approve(user_id=owner_id, post_id=post.id)

    # A later edit changes the structured CTA again, but must never
    # retroactively change what was already frozen at approval time.
    await pub_service.edit(
        user_id=owner_id, post_id=post.id, title=None, body="Shop online instead.",
        cta_text="Shop now", cta_action_type="SHOP", cta_url="https://example.com/shop",
    )
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)

    assert reloaded.approved_cta_action_type == "ORDER"
    assert reloaded.approved_cta_url == "https://example.com/order"
    assert reloaded.edited_cta_action_type == "SHOP"  # the new edit itself is not lost


async def test_update_publish_with_cta_sends_exact_call_to_action(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    post = await _make_generation_service(db_session).generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    pub_service = _make_publishing_service(db_session, client=client)
    await pub_service.edit(
        user_id=owner_id, post_id=post.id, title=None, body=_APPROVED_BODY,
        cta_text="Learn more", cta_action_type="LEARN_MORE", cta_url="https://example.com/learn",
    )
    await pub_service.approve(user_id=owner_id, post_id=post.id)

    published = await pub_service.publish(user_id=owner_id, post_id=post.id)

    assert published.workflow_status == "PUBLISHED"
    _location_resource, payload = client.create_local_post_call_log[-1]
    assert payload["callToAction"] == {"actionType": "LEARN_MORE", "url": "https://example.com/learn"}


async def test_call_publish_omits_url_entirely(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    post = await _make_generation_service(db_session).generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    pub_service = _make_publishing_service(db_session, client=client)
    await pub_service.edit(
        user_id=owner_id, post_id=post.id, title=None, body=_APPROVED_BODY,
        cta_text="Call us", cta_action_type="CALL", cta_url=None,
    )
    await pub_service.approve(user_id=owner_id, post_id=post.id)

    published = await pub_service.publish(user_id=owner_id, post_id=post.id)

    assert published.workflow_status == "PUBLISHED"
    _location_resource, payload = client.create_local_post_call_log[-1]
    assert payload["callToAction"] == {"actionType": "CALL"}
    assert "url" not in payload["callToAction"]


async def test_publish_without_cta_omits_call_to_action_key(db_session):
    """Regression-shaped, but explicit for GMB-8: a post with no
    structured CTA at all must never send `callToAction`, `null` or
    otherwise."""
    owner_id = uuid.uuid4()
    pub_service, post, client = await _approved_post(db_session, owner_id, post_type=GmbPostType.UPDATE)

    await pub_service.publish(user_id=owner_id, post_id=post.id)

    _location_resource, payload = client.create_local_post_call_log[-1]
    assert "callToAction" not in payload


async def test_google_response_cta_match_publishes_successfully(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    post = await _make_generation_service(db_session).generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    pub_service = _make_publishing_service(db_session, client=client)
    await pub_service.edit(
        user_id=owner_id, post_id=post.id, title=None, body=_APPROVED_BODY,
        cta_text="Sign up", cta_action_type="SIGN_UP", cta_url="https://example.com/signup",
    )
    await pub_service.approve(user_id=owner_id, post_id=post.id)
    # The fake's default success echo already reflects back whatever
    # `callToAction` was sent — no custom queue entry needed to prove the
    # matching case.

    published = await pub_service.publish(user_id=owner_id, post_id=post.id)

    assert published.workflow_status == "PUBLISHED"


async def test_google_response_cta_mismatch_is_a_definitive_failure(db_session):
    """GMB-8: once a resource id exists (as it does after any successful
    create), a structured-CTA mismatch is classified exactly like a body
    mismatch already is — a DEFINITIVE `PUBLISH_FAILED`, never
    `PUBLISH_UNKNOWN` (the resource id already makes retry safe via the
    existing reconciliation path, never a blind create)."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    post = await _make_generation_service(db_session).generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    pub_service = _make_publishing_service(db_session, client=client)
    await pub_service.edit(
        user_id=owner_id, post_id=post.id, title=None, body=_APPROVED_BODY,
        cta_text="Sign up", cta_action_type="SIGN_UP", cta_url="https://example.com/signup",
    )
    await pub_service.approve(user_id=owner_id, post_id=post.id)
    resolved_location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[resolved_location.google_location_resource] = [
        {
            "name": f"{resolved_location.google_location_resource}/localPosts/mismatch-1",
            "summary": _APPROVED_BODY,
            "state": "LIVE",
            "callToAction": {"actionType": "SIGN_UP", "url": "https://different.example.com"},
        }
    ]

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)

    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_FAILED"
    assert reloaded.google_post_resource_id is not None  # persisted before classification, per the module docstring


async def test_ambiguous_create_with_cta_becomes_publish_unknown(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    post = await _make_generation_service(db_session).generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    pub_service = _make_publishing_service(db_session, client=client)
    await pub_service.edit(
        user_id=owner_id, post_id=post.id, title=None, body=_APPROVED_BODY,
        cta_text="Order now", cta_action_type="ORDER", cta_url="https://example.com/order",
    )
    await pub_service.approve(user_id=owner_id, post_id=post.id)
    resolved_location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[resolved_location.google_location_resource] = [
        ExternalServiceException("timed out")
    ]

    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)

    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_UNKNOWN"
    assert reloaded.google_post_resource_id is None

    # The primary duplicate-prevention invariant holds regardless of
    # whether a CTA was involved: the next publish click is rejected
    # outright, never a second create.
    with pytest.raises(ConflictException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    assert client.create_local_post_calls == 1


async def test_legacy_post_with_cta_text_only_publishes_with_no_call_to_action(db_session):
    """GMB-8 legacy compatibility: a post approved with no structured CTA
    ever set (the exact shape every pre-GMB-8 row has — `cta_text` may be
    populated, `approved_cta_action_type`/`approved_cta_url` are NULL)
    must publish byte-identically to before GMB-8: no `callToAction`, no
    fabrication from `cta_text`."""
    owner_id = uuid.uuid4()
    pub_service, post, client = await _approved_post(db_session, owner_id, post_type=GmbPostType.UPDATE)
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.approved_cta_text == "Learn more"  # the AI-generated free text IS present
    assert reloaded.approved_cta_action_type is None  # but nothing structured was ever set
    assert reloaded.approved_cta_url is None

    published = await pub_service.publish(user_id=owner_id, post_id=post.id)

    assert published.workflow_status == "PUBLISHED"
    _location_resource, payload = client.create_local_post_call_log[-1]
    assert "callToAction" not in payload


# ----------------------------------------------------------------------
# GMB-I3-PHASE-1: approve() state enforcement — closes the confirmed
# `PUBLISH_UNKNOWN -> approve -> publish -> blind Google create` bypass.
# `_APPROVABLE_WORKFLOW_STATES = {GENERATED, EDITED}`; every other state
# must now reject `approve()` with a 409, leaving the row and Google
# untouched. `edit()`/`publish()` are deliberately NOT under test for new
# behavior here (unchanged) — only regression coverage for them below.
# ----------------------------------------------------------------------
async def test_approve_from_generated_still_succeeds(db_session):
    """Regression: the normal, intended path is unaffected."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    post = await _make_generation_service(db_session).generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    assert post.workflow_status == "GENERATED"
    pub_service = _make_publishing_service(db_session, client=client)

    approved = await pub_service.approve(user_id=owner_id, post_id=post.id)

    assert approved.workflow_status == "APPROVED"
    assert client.create_local_post_calls == 0
    assert client.get_local_post_calls == 0


async def test_approve_from_edited_still_succeeds(db_session):
    """Regression: editing first, then approving, is unaffected."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    post = await _make_generation_service(db_session).generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    pub_service = _make_publishing_service(db_session, client=client)
    edited = await pub_service.edit(user_id=owner_id, post_id=post.id, title=None, body="My own edited body.", cta_text=None)
    assert edited.workflow_status == "EDITED"

    approved = await pub_service.approve(user_id=owner_id, post_id=post.id)

    assert approved.workflow_status == "APPROVED"
    assert approved.approved_body == "My own edited body."


async def test_approve_from_approved_is_rejected(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, client = await _approved_post(db_session, owner_id)
    before_approved_at = post.approved_at

    with pytest.raises(ConflictException) as exc_info:
        await pub_service.approve(user_id=owner_id, post_id=post.id)

    assert str(exc_info.value) == _APPROVE_ALREADY_PAST_DRAFT_MESSAGE
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "APPROVED"
    assert reloaded.approved_at == before_approved_at  # untouched, not re-frozen
    assert client.create_local_post_calls == 0
    assert client.get_local_post_calls == 0


async def test_approve_from_published_is_rejected_and_resource_id_preserved(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, client = await _published_post(db_session, owner_id)
    resource_id_before = post.google_post_resource_id
    published_at_before = post.published_at
    assert resource_id_before is not None  # sanity: a real create happened

    with pytest.raises(ConflictException) as exc_info:
        await pub_service.approve(user_id=owner_id, post_id=post.id)

    assert str(exc_info.value) == _APPROVE_ALREADY_PAST_DRAFT_MESSAGE
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISHED"
    assert reloaded.google_post_resource_id == resource_id_before
    assert reloaded.published_at == published_at_before
    assert client.create_local_post_calls == 1  # only the original publish — none from the rejected approve
    assert client.get_local_post_calls == 0


async def test_approve_from_publish_failed_is_rejected_and_resource_id_preserved(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, client = await _publish_failed_post(db_session, owner_id)
    resource_id_before = post.google_post_resource_id  # None for a definitive create-time rejection
    error_before = post.publish_error
    calls_before = client.create_local_post_calls

    with pytest.raises(ConflictException) as exc_info:
        await pub_service.approve(user_id=owner_id, post_id=post.id)

    assert str(exc_info.value) == _APPROVE_ALREADY_PAST_DRAFT_MESSAGE
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_FAILED"
    assert reloaded.google_post_resource_id == resource_id_before
    assert reloaded.publish_error == error_before  # untouched
    assert client.create_local_post_calls == calls_before  # no new Google call from the rejected approve
    assert client.get_local_post_calls == 0


async def test_approve_from_publish_unknown_is_rejected_with_distinct_message_and_zero_google_calls(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, client = await _publish_unknown_post(db_session, owner_id)
    calls_before = client.create_local_post_calls
    assert post.google_post_resource_id is None

    with pytest.raises(ConflictException) as exc_info:
        await pub_service.approve(user_id=owner_id, post_id=post.id)

    # Distinct from `_APPROVE_ALREADY_PAST_DRAFT_MESSAGE` — this is the
    # SAME wording `publish()` already uses for this state, not a new
    # error code, per GMB-I3-PHASE-1's explicit instruction.
    assert str(exc_info.value) == _PUBLISH_UNKNOWN_MESSAGE
    assert str(exc_info.value) != _APPROVE_ALREADY_PAST_DRAFT_MESSAGE
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_UNKNOWN"
    assert reloaded.google_post_resource_id is None  # never fabricated by the rejected approve
    assert reloaded.approved_at is not None  # the ORIGINAL approval (before publish went unknown) is untouched
    assert client.create_local_post_calls == calls_before  # zero Google calls from the rejected approve itself
    assert client.get_local_post_calls == 0


async def test_critical_regression_publish_unknown_approve_then_publish_never_creates_a_duplicate(db_session):
    """THE primary security/data-integrity regression test for
    GMB-I3-PHASE-1. Before this phase, this exact sequence would: (1)
    silently succeed at `approve()`, flipping `workflow_status` to
    `APPROVED` without clearing `google_post_resource_id` (only `edit()`
    does that); (2) `publish()` would then see `google_post_resource_id is
    None`, treat it as a first attempt, and issue a SECOND, blind
    `create_local_post` call — a real, duplicate Google Local Post, with no
    way to know whether the original ambiguous attempt also succeeded.
    """
    owner_id = uuid.uuid4()
    pub_service, post, client = await _publish_unknown_post(db_session, owner_id)
    assert client.create_local_post_calls == 1  # the one ambiguous attempt that produced PUBLISH_UNKNOWN

    # Step 2/3: POST /approve -> 409.
    with pytest.raises(ConflictException):
        await pub_service.approve(user_id=owner_id, post_id=post.id)

    # Step 4/5: state and resource id are exactly as they were.
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_UNKNOWN"
    assert reloaded.google_post_resource_id is None

    # Step 6: zero Google calls from the rejected approve.
    assert client.create_local_post_calls == 1
    assert client.get_local_post_calls == 0

    # Step 7/8: POST /publish is STILL rejected with the existing
    # PUBLISH_UNKNOWN publish error — the approve rejection did not
    # silently move the state machine forward.
    with pytest.raises(ConflictException) as exc_info:
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    assert str(exc_info.value) == _PUBLISH_UNKNOWN_MESSAGE

    # Step 9: `create_local_post` was called exactly once across the WHOLE
    # sequence (the original ambiguous attempt) — never a second, duplicate
    # create.
    assert client.create_local_post_calls == 1
    final = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert final.workflow_status == "PUBLISH_UNKNOWN"
    assert final.google_post_resource_id is None


async def test_stale_client_approve_after_concurrent_publish_is_rejected(db_session):
    """Two independent `GmbPostPublishingService` instances stand in for
    two browser tabs on the same post — neither shares any in-process
    state, only the same underlying (rollback) `db_session`, so this
    exercises the backend's OWN re-check of current persisted state, not
    any frontend guard. 'Tab A' publishes the post to an ambiguous outcome;
    'Tab B' — which never re-fetched after Tab A's action, exactly like a
    stale second tab or a direct API caller — then sends `approve()`
    against the same `post_id` and must be rejected based on the CURRENT
    persisted state, not whatever Tab B last knew."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    gen_service = _make_generation_service(db_session)
    post = await gen_service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    tab_a = _make_publishing_service(db_session, client=client)
    tab_b = _make_publishing_service(db_session, client=client)  # a second, independent service instance

    # Tab A: the normal flow, up to and including an ambiguous publish.
    await tab_a.approve(user_id=owner_id, post_id=post.id)
    client.create_local_post_queue[location.google_location_resource] = [
        ExternalServiceException("Google localPosts.create failed: timed out")
    ]
    with pytest.raises(ExternalServiceException):
        await tab_a.publish(user_id=owner_id, post_id=post.id)

    # Tab B never saw any of that — it still believes (from whenever it
    # last loaded) that the post is approvable, and sends approve() blind.
    with pytest.raises(ConflictException) as exc_info:
        await tab_b.approve(user_id=owner_id, post_id=post.id)
    assert str(exc_info.value) == _PUBLISH_UNKNOWN_MESSAGE

    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_UNKNOWN"
    assert reloaded.google_post_resource_id is None
    assert client.create_local_post_calls == 1  # Tab A's one ambiguous attempt only — Tab B created nothing


# ----------------------------------------------------------------------
# GMB-I3-PHASE-1: legitimate-transition regressions — edit()/publish()
# are UNCHANGED and must keep working exactly as before this phase.
# ----------------------------------------------------------------------
async def test_edit_from_published_still_works_and_clears_resource_id(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, client = await _published_post(db_session, owner_id)
    assert post.google_post_resource_id is not None

    edited = await pub_service.edit(user_id=owner_id, post_id=post.id, title=None, body="A brand-new version.", cta_text=None)

    assert edited.workflow_status == "EDITED"
    assert edited.google_post_resource_id is None
    assert edited.google_post_content_expires_at is None


async def test_edit_from_publish_unknown_still_works_and_clears_resource_id(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, client = await _publish_unknown_post(db_session, owner_id)
    assert post.google_post_resource_id is None  # already None, but edit() must still succeed and reset cleanly

    edited = await pub_service.edit(
        user_id=owner_id, post_id=post.id, title=None, body="Revised after manual verification.", cta_text=None,
    )

    assert edited.workflow_status == "EDITED"
    assert edited.google_post_resource_id is None

    # The only sanctioned recovery: a fresh approve + publish now succeeds
    # and creates exactly one new post.
    await pub_service.approve(user_id=owner_id, post_id=post.id)
    recovered = await pub_service.publish(user_id=owner_id, post_id=post.id)
    assert recovered.workflow_status == "PUBLISHED"
    assert client.create_local_post_calls == 2  # the original ambiguous attempt + this one recovery create


async def test_publish_from_approved_still_works(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, client = await _approved_post(db_session, owner_id)

    published = await pub_service.publish(user_id=owner_id, post_id=post.id)

    assert published.workflow_status == "PUBLISHED"
    assert client.create_local_post_calls == 1


async def test_publish_from_publish_failed_still_works_as_a_retry(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, client = await _publish_failed_post(db_session, owner_id)
    calls_before = client.create_local_post_calls  # 1: the original definitive-failure attempt

    retried = await pub_service.publish(user_id=owner_id, post_id=post.id)

    assert retried.workflow_status == "PUBLISHED"
    assert client.create_local_post_calls == calls_before + 1  # the retry's own, separate create call


async def test_publish_from_publish_unknown_remains_blocked(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, client = await _publish_unknown_post(db_session, owner_id)
    calls_before = client.create_local_post_calls

    with pytest.raises(ConflictException) as exc_info:
        await pub_service.publish(user_id=owner_id, post_id=post.id)

    assert str(exc_info.value) == _PUBLISH_UNKNOWN_MESSAGE
    assert client.create_local_post_calls == calls_before


# ----------------------------------------------------------------------
# POST-SAFE-1: a failed publish that left a Google post must never be edited
# (or discarded and restored) into a second Google post.
# ----------------------------------------------------------------------
async def _publish_failed_with_google_copy(db_session, owner_id, *, client: FakeGoogleBusinessProfileClient | None = None):
    """Google CREATED a post (a resource id is persisted) but its content didn't
    match the approved text, so the attempt is a definitive PUBLISH_FAILED while
    a post may be live on Google."""
    client = client or FakeGoogleBusinessProfileClient()
    pub_service, post, client = await _approved_post(db_session, owner_id, client=client)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [
        {"name": f"{location.google_location_resource}/localPosts/copy-1", "summary": "Not what was approved", "state": "LIVE"}
    ]
    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_FAILED"
    assert reloaded.google_post_resource_id == f"{location.google_location_resource}/localPosts/copy-1"
    return pub_service, reloaded, client


def _dump(post) -> dict:
    from app.schemas.post import GmbPostResponse

    return GmbPostResponse.model_validate(post).model_dump(mode="json")


async def test_post_response_google_post_may_exist_true_false_cases(db_session):
    _svc, with_copy, _c = await _publish_failed_with_google_copy(db_session, uuid.uuid4())
    _svc, no_copy, _c = await _publish_failed_post(db_session, uuid.uuid4())
    _svc, published, _c = await _published_post(db_session, uuid.uuid4())
    _svc, approved, _c = await _approved_post(db_session, uuid.uuid4())

    assert _dump(with_copy)["google_post_may_exist"] is True
    assert _dump(no_copy)["google_post_may_exist"] is False
    assert _dump(published)["google_post_may_exist"] is False
    assert _dump(approved)["google_post_may_exist"] is False
    assert "google_post_resource_id" not in _dump(with_copy)  # still never exposed


async def test_edit_publish_failed_with_resource_id_is_refused_and_keeps_id(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, _client = await _publish_failed_with_google_copy(db_session, owner_id)
    resource_id = post.google_post_resource_id

    with pytest.raises(ConflictException) as excinfo:
        await pub_service.edit(user_id=owner_id, post_id=post.id, title=None, body="A different version.", cta_text=None)
    assert excinfo.value.errors[0]["reason"] == "GOOGLE_POST_MAY_EXIST"

    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_FAILED"
    assert reloaded.google_post_resource_id == resource_id
    assert reloaded.edited_body is None


async def test_discard_publish_failed_with_resource_id_is_refused_and_keeps_id(db_session):
    """discard → restore clears the Google link, so it would bypass the edit guard."""
    owner_id = uuid.uuid4()
    pub_service, post, _client = await _publish_failed_with_google_copy(db_session, owner_id)

    with pytest.raises(ConflictException) as excinfo:
        await pub_service.discard(user_id=owner_id, post_id=post.id)
    assert excinfo.value.errors[0]["reason"] == "GOOGLE_POST_MAY_EXIST"

    reloaded = await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)
    assert reloaded.workflow_status == "PUBLISH_FAILED"
    assert reloaded.google_post_resource_id is not None


async def test_edit_publish_failed_without_resource_id_still_allowed(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, _client = await _publish_failed_post(db_session, owner_id)
    assert post.google_post_resource_id is None

    edited = await pub_service.edit(user_id=owner_id, post_id=post.id, title=None, body="A corrected version.", cta_text=None)
    assert edited.workflow_status == "EDITED"


async def test_discard_publish_failed_without_resource_id_still_allowed(db_session):
    owner_id = uuid.uuid4()
    pub_service, post, _client = await _publish_failed_post(db_session, owner_id)

    discarded = await pub_service.discard(user_id=owner_id, post_id=post.id)
    assert discarded.workflow_status == "DISCARDED"


async def test_retry_publish_failed_with_resource_id_never_creates_again(db_session):
    """The safe path the app offers: retry the approved text. It reconciles
    against the stored id (GET) and never issues a second create."""
    owner_id = uuid.uuid4()
    pub_service, post, client = await _publish_failed_with_google_copy(db_session, owner_id)
    assert client.create_local_post_calls == 1

    # Google's copy still doesn't match → definitive failure again, no create.
    with pytest.raises(ExternalServiceException):
        await pub_service.publish(user_id=owner_id, post_id=post.id)
    assert client.create_local_post_calls == 1
    assert client.get_local_post_call_log == [post.google_post_resource_id]

    # Google's copy now matches the approved text → PUBLISHED, still no create.
    client.get_local_post_queue[post.google_post_resource_id] = [
        {"name": post.google_post_resource_id, "summary": _APPROVED_BODY, "state": "LIVE"}
    ]
    published = await pub_service.publish(user_id=owner_id, post_id=post.id)
    assert published.workflow_status == "PUBLISHED"
    assert client.create_local_post_calls == 1
